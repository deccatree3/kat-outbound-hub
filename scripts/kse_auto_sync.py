"""KSE OMS → QSM 자동 송장 등록 스크립트.

GH Actions cron 이 매일 KST 17시 실행 (초기값, 필요 시 workflow yaml 편집).

흐름:
  1. KSE OMS 로그인 → 검색 API → {장바구니번호(packNo): 송장번호} 매핑 획득
  2. DB 에 저장된 pending brief 중 아직 consumed 안 된 것 조회
  3. 각 brief 안 (orderNo, packNo) 을 KSE 매핑과 대조 → (orderNo, waybill) 페어 생성
  4. 대상 orderNo 의 QSM 현재 상태 조회 → 이미 배송중(4)/배송완료(5) 이면 skip (중복 등록 방지)
  5. 남은 것 QSM SetSendingInfo API 로 등록
  6. brief 안 모든 orderNo 가 처리됐으면 consumed_at 마크
  7. Slack Webhook 알림 (새 등록 or 실패 있을 때만)

환경변수 (GH Secrets):
  DATABASE_URL              — Supabase pg URL
  KSE_URKEY / KSE_PASSWORD  — KSE OMS 자격증명
  QOO10_API_KEY / QOO10_USER_ID / QOO10_PASSWORD — QSM 자격증명
  SLACK_WEBHOOK_URL         — 실패/변화 알림 (없으면 stdout 만)
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import sys
import traceback
from datetime import timedelta
from typing import Any

# 프로젝트 루트를 path 에 추가 (스크립트 단독 실행 시)
_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from qoo10 import api_client as qapi
from qoo10 import generator as qgen
from qoo10 import kse_client as ksec


KST = _dt.timezone(_dt.timedelta(hours=9))


def _now_kst_str() -> str:
    return _dt.datetime.now(KST).strftime("%Y-%m-%d %H:%M KST")


def _kse_collect(days_back: int = 1, days_fwd: int = 1) -> dict[str, str]:
    """KSE OMS 로그인 → 검색 → {packNo: waybill}."""
    today = _dt.datetime.now(KST).date()
    return ksec.fetch_waybills(today - timedelta(days=days_back),
                               today + timedelta(days=days_fwd))


def _qsm_current_stat(sak: str, order_no: str) -> str | None:
    """QSM 에서 해당 orderNo 의 현재 ShippingStat 조회. 없으면 None."""
    today = _dt.datetime.now(KST).date()
    sd = (today - timedelta(days=45)).strftime('%Y%m%d')
    ed = (today + timedelta(days=1)).strftime('%Y%m%d')
    stat, _item = qapi.fetch_order_by_no(sak, order_no, sd, ed)
    return stat


def run() -> dict[str, Any]:
    started_at = _now_kst_str()
    result: dict[str, Any] = {
        "started_at": started_at,
        "kse_map_size": 0,
        "briefs_scanned": 0,
        "attempted": 0,
        "registered": 0,
        "already_shipped_skipped": 0,
        "failed": 0,
        "brief_marks": [],
        "errors": [],
        "top_error": None,
        # KSE 지연 감지 — pending brief 에 있는데 KSE 매핑에 없는 (orderNo, packNo)
        "kse_delayed": [],
    }

    try:
        kse_map = _kse_collect(days_back=14)
    except Exception as ex:
        result["top_error"] = f"KSE 수집 실패: {ex}"
        return result
    result["kse_map_size"] = len(kse_map)
    if not kse_map:
        return result

    try:
        pending = qgen.list_pending_briefs(include_consumed=False, limit=100)
    except Exception as ex:
        result["top_error"] = f"pending brief 조회 실패: {ex}"
        return result
    result["briefs_scanned"] = len(pending)
    if not pending:
        return result

    try:
        sak = qapi.get_sak()
    except Exception as ex:
        result["top_error"] = f"QSM SAK 발급 실패: {ex}"
        return result

    # 이미 송장이 등록됐거나 그 이후로 진행된 상태 = 재등록 금지(skip).
    # 배송중(4)만 보면 배송완료(5)로 넘어간 주문을 못 걸러 재등록 시도→QSM -1 거부.
    DONE_STATS = {qapi.SHIPPING_STAT_DELIVERY, qapi.SHIPPING_STAT_DELIVERED}  # 4 배송중 / 5 배송완료

    for pb in pending:
        try:
            content, _fname = qgen.load_pending_brief(pb["id"])
            rows = qgen.parse_qsm_csv(content)
        except Exception as ex:
            result["errors"].append({"brief_id": pb["id"], "phase": "parse", "detail": str(ex)})
            continue

        brief_total = 0
        brief_success = 0
        brief_skipped = 0

        for r in rows:
            cart = str(r.get("장바구니번호", "") or "").strip()
            order = str(r.get("주문번호", "") or "").strip()
            if not cart or not order:
                continue

            # QSM 현재 상태 사전 조회 — 매핑 유무 판단 이전에 실행
            # (예전에 대시보드에서 수동 등록한 경우 KSE 매핑에 없어도 QSM 상 배송중일 수 있음)
            try:
                cur_stat = _qsm_current_stat(sak, order)
            except Exception:
                cur_stat = None

            if cart not in kse_map:
                # KSE 매핑 없음
                if cur_stat in DONE_STATS:
                    # 이미 QSM 에 등록됨 (예전 수동 처리) → 완료로 간주
                    brief_total += 1
                    brief_skipped += 1
                    result["already_shipped_skipped"] += 1
                else:
                    # 진짜 KSE 지연
                    result["kse_delayed"].append({
                        "brief_id": pb["id"],
                        "order_no": order,
                        "pack_no": cart,
                        "work_date": pb.get("work_date"),
                        "created_at": pb.get("created_at"),
                    })
                continue

            # KSE 매핑 있음
            waybill = kse_map[cart]
            brief_total += 1

            if cur_stat in DONE_STATS:
                brief_skipped += 1
                result["already_shipped_skipped"] += 1
                continue

            result["attempted"] += 1
            try:
                reg = qapi.register_waybill(sak, order_no=order, tracking_no=waybill)
            except Exception as ex:
                result["failed"] += 1
                result["errors"].append({
                    "brief_id": pb["id"], "order_no": order, "waybill": waybill,
                    "phase": "SetSendingInfo", "detail": str(ex),
                })
                continue

            if reg.get("ok"):
                result["registered"] += 1
                brief_success += 1
            else:
                result["failed"] += 1
                result["errors"].append({
                    "brief_id": pb["id"], "order_no": order, "waybill": waybill,
                    "phase": "SetSendingInfo", "code": reg.get("code"), "msg": reg.get("msg"),
                })

        if brief_total > 0 and (brief_success + brief_skipped) == brief_total:
            try:
                qgen.mark_brief_consumed(pb["id"])
                result["brief_marks"].append(pb["id"])
            except Exception as ex:
                result["errors"].append({
                    "brief_id": pb["id"], "phase": "mark_consumed", "detail": str(ex),
                })

    result["finished_at"] = _now_kst_str()
    return result


def _overdue_days(d: dict, today) -> int:
    """출고요청일(work_date, 없으면 created_at 날짜)로부터 경과 캘린더일. 불명이면 0."""
    wd = d.get("work_date")
    if wd is None:
        ca = d.get("created_at")
        wd = ca.date() if hasattr(ca, "date") else None
    if wd is None:
        return 0
    try:
        return (today - wd).days
    except Exception:
        return 0


def _fmt_req_date(d: dict) -> str:
    wd = d.get("work_date")
    if wd is None:
        ca = d.get("created_at")
        wd = ca.date() if hasattr(ca, "date") else None
    try:
        return wd.strftime("%m/%d")
    except Exception:
        return "?"


def _build_slack_attachments(result: dict[str, Any]) -> list:
    """Slack attachments 생성 (순수 함수 — 테스트 가능).

    색/이모지: 🟢 good = 정상, 🔴 danger = 이슈.
    발송 규칙:
      - 🔴 치명적 실패 / QSM 등록 실패 / KSE 송장 미등록(출고요청 1일+ 경과)
      - 🟢 새 등록 있고 이슈 없음
      - 둘 다 아니면 [] (조용) — 당일(경과0) KSE 미발급은 아직 정상이라 알림 안 함.
    """
    today = _dt.datetime.now(KST).date()
    started = result.get("started_at")

    # KSE 미등록 — 주문 단위 중복 제거(같은 주문이 중복 brief에 들어갈 수 있음), 가장 오래된 날짜 유지
    uniq: dict = {}
    for d in result.get("kse_delayed", []):
        k = str(d.get("order_no") or d.get("pack_no") or "")
        if not k:
            continue
        if k not in uniq or _overdue_days(d, today) > _overdue_days(uniq[k], today):
            uniq[k] = d
    overdue = sorted((d for d in uniq.values() if _overdue_days(d, today) >= 1),
                     key=lambda d: -_overdue_days(d, today))

    registered = result.get("registered", 0)
    failed = result.get("failed", 0)
    top_error = result.get("top_error")
    has_red = bool(top_error) or failed > 0 or len(overdue) > 0
    has_green = registered > 0
    if not has_red and not has_green:
        return []

    atts: list = []
    if has_red:
        if top_error:
            atts.append({
                "color": "danger",
                "title": "🔴 KSE→QSM 치명적 실패",
                "text": f"*원인*: {top_error}",
                "footer": "kat-outbound-hub",
            })
        if failed > 0:
            errs = "\n".join(
                f"• 주문 {e.get('order_no')} (brief#{e.get('brief_id')}): "
                f"{e.get('msg') or e.get('detail') or e.get('code')}"
                for e in result.get("errors", []) if e.get("order_no")
            )
            atts.append({
                "color": "danger",
                "title": f"🔴 QSM 송장 등록 실패 {failed}건 (성공 {registered})",
                "text": f"*실행* {started}\n{errs}",
                "footer": "kat-outbound-hub",
            })
        if overdue:
            lines = "\n".join(
                f"• 출고요청 {_fmt_req_date(d)} (D+{_overdue_days(d, today)}) · "
                f"주문 {d.get('order_no')} · packNo {d.get('pack_no')}"
                for d in overdue[:15]
            )
            more = f"\n... 외 {len(overdue) - 15}건" if len(overdue) > 15 else ""
            packs = ", ".join(str(d.get("pack_no")) for d in overdue if d.get("pack_no"))
            atts.append({
                "color": "danger",
                "title": f"🔴 KSE 송장 미등록 — KSE 문의 필요 {len(overdue)}건",
                "text": (f"*실행* {started}\n"
                         f"출고요청됐으나 KSE OMS에 운송장번호가 아직 없습니다. "
                         f"KSE에 등록 여부·예정일을 문의하세요(또는 출고요청서 업로드 확인).\n"
                         f"{lines}{more}\n\n"
                         f"*📋 KSE 문의용 packNo*: {packs}"),
                "footer": "kat-outbound-hub",
            })
        if has_green:
            atts.append({
                "color": "good",
                "title": f"🟢 (참고) 신규 등록 {registered}건 완료",
                "footer": "kat-outbound-hub",
            })
    else:
        atts.append({
            "color": "good",
            "title": f"🟢 KSE→QSM 송장 등록 정상 · {registered}건 완료",
            "text": (f"*실행* {started}\n"
                     f"등록 {registered} · KSE매핑 {result.get('kse_map_size', 0)} · "
                     f"brief {result.get('briefs_scanned', 0)}개 · "
                     f"중복skip {result.get('already_shipped_skipped', 0)} · "
                     f"완료처리 {len(result.get('brief_marks', []))}\n"
                     f"KSE 미등록 대기 0건 — 이슈 없음"),
            "footer": "kat-outbound-hub",
        })
    return atts


def _notify_slack(webhook: str, result: dict[str, Any]) -> None:
    """🟢 정상 / 🔴 이슈 Slack 알림. 변화 없으면 조용."""
    atts = _build_slack_attachments(result)
    if not atts:
        return
    try:
        import requests
        requests.post(webhook, json={"attachments": atts}, timeout=10)
    except Exception as ex:
        print(f"[slack notify failed] {ex}", file=sys.stderr)


def main() -> int:
    try:
        result = run()
    except Exception as ex:
        traceback.print_exc()
        result = {
            "started_at": _now_kst_str(), "top_error": f"unhandled: {ex}",
            "registered": 0, "failed": 0, "errors": [],
        }

    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))

    webhook = os.environ.get("SLACK_WEBHOOK_URL")
    if webhook:
        _notify_slack(webhook, result)

    if result.get("top_error"):
        return 1
    if result.get("failed", 0) > 0:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
