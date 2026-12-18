"""큐텐 배송상태 반영 (통합 채널 ledger). 순서:
  1) 취소 반영 — QSM 클레임 조회 → 취소 완료는 '취소', 취소 요청 중은 비고 표시 (qsm_sync)
  2) 국내 송장 재전송 — 출고지시인데 QSM 송장 등록 못 한 국내건(KSE 실서버 K번호) 다시 등록.
     ※ 이 단계만 QSM 쓰기. 정상 흐름은 대시보드 배송접수 직후 즉시 전송, 여기는 실패분 재시도.
  3) QSM 배송중(4)·배송완료(5)를 읽어 상태 맞춤 (국내·일본 공통, 기존 kse_auto_sync 처리분 포함)
ledger 에 있는 주문만 갱신하고 새 주문은 넣지 않는다. 상태는 앞으로만 진행 → 여러 번 돌아도 안전.
Slack: 조치가 필요할 때만 (이미 출고지시·배송중인 주문의 취소/취소요청, 송장 전송 실패).

새 큐텐 API ID(재발급 키)일 때만 운영. 구형 키면 아무것도 하지 않고 종료.

사용:  python scripts/qoo10_status_sync.py [--dry-run]   (dry-run = 쓰기·Slack 없이 계획만 출력)
환경변수: DATABASE_URL, QOO10_API_KEY(…), SLACK_WEBHOOK_URL(선택)
"""
import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)



def plan_updates(ledger_rows, shipping_rows, delivered_rows):
    """ledger 진행 중 주문 × QSM 상태 → [(order_no, to_status, fields)]  (순수 함수)."""
    from db import qoo10_ledger as L
    ship = {str(o.get('orderNo')): o for o in shipping_rows}
    done = {str(o.get('orderNo')): o for o in delivered_rows}
    out = []
    for r in ledger_rows:
        no, cur = str(r['order_no']), r['status']
        q = done.get(no)
        to = L.DELIVERED if q else None
        if q is None:
            q = ship.get(no)
            to = L.SHIPPING if q else None
        if q is None:
            continue
        fields = {'qsm_stat': '5' if to == L.DELIVERED else '4'}
        if q.get('TrackingNo'):
            fields['waybill'] = str(q['TrackingNo'])
        if q.get('DeliveryCompany'):
            fields['shipping_corp'] = str(q['DeliveryCompany'])
        if to == cur:
            if fields.get('waybill') and not r.get('waybill'):
                out.append((no, None, fields))      # 상태 그대로, 송장만 보충
            continue
        if L.can_transition(cur, to):
            out.append((no, to, fields))
    return out


def build_alert(cres, w):
    """조치 필요 Slack payload, 없으면 None (순수 함수)."""
    from channels.cachers_qoo10 import qsm_sync as QS
    lines = []
    stop = [i for i in cres['cancelled'] + cres['requested'] if QS.needs_stop(i)]
    if stop:
        lines.append('*출고 중지·회수 확인 필요* (이미 출고지시·배송중인 주문의 취소/취소요청)')
        lines += [f"• {i['order_no']} — {i['claim']} ({i.get('reason') or '-'})" for i in stop]
    if w['failed']:
        lines.append(f"*국내 송장 QSM 등록 실패 {len(w['failed'])}건* (다음 회차 재시도)")
        lines += [f'• {no} — {msg[:120]}' for no, msg in w['failed'][:20]]
    if not lines:
        return None
    return {'attachments': [{'color': 'danger', 'title': '🔴 큐텐 통합 — 확인 필요',
                             'text': '\n'.join(lines), 'footer': 'kat-outbound-hub'}]}


def _notify(cres, w):
    payload = build_alert(cres, w)
    hook = os.environ.get('SLACK_WEBHOOK_URL')
    if not payload or not hook:
        return
    import requests
    try:
        requests.post(hook, json=payload, timeout=10)
    except Exception as ex:
        print(f'Slack 전송 실패: {ex}', file=sys.stderr)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true')
    a = ap.parse_args(argv)

    from qoo10 import api_client as qapi
    if not qapi.is_reissued_key():
        print('큐텐 API 가 재발급 키(새 API ID)가 아님 — 운영 대기, 건너뜀')
        return 0

    from db import qoo10_ledger as L
    from channels.cachers_qoo10 import qsm_sync as QS
    from channels.cachers_qoo10.collect import fetch_qsm_orders
    open_stats = [L.COLLECTED, L.HOLD, L.DISPATCHED, L.SHIPPING]
    ledger_rows = L.list_orders(statuses=open_stats, limit=20000)
    if not ledger_rows:
        print('진행 중 주문 없음')
        return 0

    # 1) 취소 반영
    cplan = QS.plan_cancellations(ledger_rows, QS.fetch_claims())
    if a.dry_run:
        for no, kind, prev, c in cplan:
            print(f'[dry-run] 취소 {no}: {kind} (현재 {prev}) {c.get("claimStatus")}')
        cres = {'cancelled': [], 'requested': []}
    else:
        cres = QS.apply_cancellations(cplan)
    print(f'취소 반영: 취소 {len(cres["cancelled"])} · 취소요청 {len(cres["requested"])}'
          + (f' (예정 {len(cplan)})' if a.dry_run else ''))

    # 2) 국내 송장 재전송
    w = QS.send_kr_waybills(dry_run=a.dry_run)
    print(f'국내 송장 전송: 대상 {w["targets"]} · 성공 {len(w["ok"])} · 실패 {len(w["failed"])}'
          + (f' · 보류({w["blocked"]})' if w['blocked'] else '') + (' [dry-run]' if a.dry_run else ''))

    if not a.dry_run:
        _notify(cres, w)
        ledger_rows = L.list_orders(statuses=open_stats, limit=20000)

    # 3) QSM 배송중·배송완료 반영
    shipping = fetch_qsm_orders(stats=('4',))
    delivered = fetch_qsm_orders(stats=('5',))
    plan = plan_updates(ledger_rows, shipping, delivered)

    n = {'SHIPPING': 0, 'DELIVERED': 0, 'waybill_only': 0}
    for no, to, fields in plan:
        if a.dry_run:
            print(f'[dry-run] {no}: → {to or "(송장 보충)"} {fields}')
            continue
        if to is None:
            L.set_fields([no], action='qsm_sync', **fields)
            n['waybill_only'] += 1
        elif L.transition([no], to, action='qsm_sync', **fields)['moved']:
            n[to] += 1
    print(f'진행 중 {len(ledger_rows)}건 / QSM 배송중 {len(shipping)} · 배송완료 {len(delivered)} → '
          f'반영 예정 {len(plan)}건' + ('' if a.dry_run else f' (배송중 {n["SHIPPING"]} · 배송완료 '
                                          f'{n["DELIVERED"]} · 송장보충 {n["waybill_only"]})'))
    return 0


if __name__ == '__main__':
    sys.exit(main())
