"""통합 채널 ↔ QSM 쓰기·클레임 반영 (UI 없음, 대시보드 버튼과 cron 공용).

1) 국내 송장 전송 — KSE 국내 배송접수로 송장번호(K번호)가 발급되면 바로 QSM 에 등록(택배사 KSE).
   배송준비 전환이 안 되는 주문(발송기한 경과 등)도 송장 등록으로 신규주문→배송중이 되므로
   입고완료 같은 늦은 시점이 아니라 발급 즉시 보낸다. 실패 건은 출고지시 상태로 남고 cron 이 재시도.
   안전장치:
     - 새 큐텐 API ID(재발급 키)일 때만 (통합 채널 운영 원칙)
     - KSE 실서버 접수건만 (batch_ref='kse_live') — 테스트서버 K번호는 절대 QSM 에 보내지 않음
     - 취소된 주문 제외 (ledger 상태가 출고지시인 건만)

2) 취소 반영 — QSM 클레임 조회(ShippingBasic.GetClaimInfo_V3, 기간 최대 90일, search_Sdate/Edate).
   ClaimStat 3 = 'キャンセル : 処理完了'(취소 완료), 6 = '返品 : 処理完了'(반품 완료) 실조회 확인(2026-12-18).
   그 밖의 코드는 문서 미확보 → 코드값이 아니라 claimStatus 문구로 판정:
     'キャンセル' + '完了' → 취소(CANCELLED, 종료)
     'キャンセル' 그 외(요청·처리중)  → 상태 유지, 비고에 '취소요청 중'
   반품(返品)은 배송 후 일이라 상태를 바꾸지 않는다.
"""
from typing import Dict, Iterable, List, Optional

SHIPPING_CORP_KSE = 'KSE'          # QSM 국내건 DeliveryCompany 값 그대로 (실조회 24/24)
KSE_LIVE = 'kse_live'              # ledger.batch_ref — KSE 실서버 접수 표시
KSE_TEST = 'kse_test'
CLAIM_STATS = ('1', '2', '3')      # 취소 관련 후보 코드 (3 확인, 1·2 는 문구로 재판정)
CLAIM_DAYS = 14


# ── 1) 국내 송장 전송 ─────────────────────────────────────────────

def waybill_blocker() -> Optional[str]:
    """지금 QSM 송장 전송을 하면 안 되는 이유(없으면 None)."""
    from qoo10 import api_client as qapi
    if not qapi.is_reissued_key():
        return '큐텐 새 API ID 등록 전 — 송장 전송 대기 (등록 후 자동 전송)'
    return None


def kr_waybill_targets(order_nos: Optional[Iterable[str]] = None) -> List[dict]:
    """전송 대상: 국내 · 출고지시 · K번호 있음 · KSE 실서버 접수."""
    from db import qoo10_ledger as L
    rows = L.list_orders(route='KR', statuses=[L.DISPATCHED], limit=5000,
                         order_nos=list(order_nos) if order_nos is not None else None)
    return [r for r in rows if r.get('kse_k_no') and r.get('batch_ref') == KSE_LIVE]


def send_kr_waybills(order_nos: Optional[Iterable[str]] = None, dry_run: bool = False) -> Dict:
    """K번호를 QSM 에 송장 등록. 성공 → 배송중(SHIPPING), 실패 → 오류 기록(출고지시 유지).
    반환: {'blocked': 사유|None, 'targets': n, 'ok': [...], 'failed': [(주문, 메시지)], 'dry_run': bool}
    """
    from db import qoo10_ledger as L
    out = {'blocked': None, 'targets': 0, 'ok': [], 'failed': [], 'dry_run': dry_run}
    targets = kr_waybill_targets(order_nos)
    out['targets'] = len(targets)
    if not targets:
        return out
    out['blocked'] = waybill_blocker()
    if out['blocked'] or dry_run:
        return out
    from qoo10 import api_client as qapi
    sak = qapi.get_sak()
    for r in targets:
        no, k = str(r['order_no']), str(r['kse_k_no'])
        try:
            res = qapi.register_waybill(sak, no, k, SHIPPING_CORP_KSE)
        except Exception as ex:
            res = {'ok': False, 'code': type(ex).__name__, 'msg': str(ex)}
        if res.get('ok'):
            L.transition([no], L.SHIPPING, action='qsm_waybill', waybill=k,
                         shipping_corp=SHIPPING_CORP_KSE, qsm_stat='4')
            out['ok'].append(no)
        else:
            msg = f"{res.get('code')} {res.get('msg')}"
            L.record_error(no, 'qsm_waybill', msg)
            out['failed'].append((no, msg))
    return out


# ── 2) 취소 반영 ──────────────────────────────────────────────────

def fetch_claims(days: int = CLAIM_DAYS, stats=CLAIM_STATS) -> List[dict]:
    """QSM 클레임(취소 관련) 목록. 주문번호 중복 시 마지막 값."""
    import datetime
    import json

    import requests

    from qoo10 import api_client as qapi
    from utils.timezone import kst_today
    days = min(int(days), 89)
    end = kst_today() + datetime.timedelta(days=1)
    start = end - datetime.timedelta(days=days)
    sak = qapi.get_sak()
    by_no = {}
    for cs in stats:
        r = requests.get(qapi.BASE_URL, params={
            'v': '1.0', 'returnType': 'json', 'method': 'ShippingBasic.GetClaimInfo_V3',
            'key': sak, 'ClaimStat': cs,
            'search_Sdate': start.strftime('%Y%m%d'), 'search_Edate': end.strftime('%Y%m%d'),
        }, timeout=60)
        r.raise_for_status()
        data = json.loads(r.text)
        if str(data.get('ResultCode')) != '0':
            raise RuntimeError(f"클레임 조회 실패 ClaimStat={cs}: {data.get('ResultCode')} {data.get('ResultMsg')}")
        for c in data.get('ResultObject') or []:
            by_no[str(c.get('orderNo'))] = c
    return list(by_no.values())


def claim_kind(claim_status: str) -> Optional[str]:
    """'cancelled'(취소 완료) / 'cancel_requested'(취소 요청·처리중) / None(반품 등 무관)."""
    s = str(claim_status or '')
    if 'キャンセル' not in s and '취소' not in s and 'cancel' not in s.lower():
        return None
    return 'cancelled' if ('完了' in s or '완료' in s or 'complete' in s.lower()) else 'cancel_requested'


CANCEL_REQ_NOTE = '취소요청 중'


def plan_cancellations(ledger_rows: List[dict], claims: List[dict]) -> List[tuple]:
    """(주문번호, 'cancelled'|'cancel_requested', 원래상태, claim) 목록 — 순수 함수.
    이미 같은 처리가 된 건(취소 상태 / 비고 동일)은 뺀다."""
    from db import qoo10_ledger as L
    cl = {str(c.get('orderNo')): c for c in claims}
    out = []
    for r in ledger_rows:
        no = str(r['order_no'])
        c = cl.get(no)
        kind = claim_kind(c.get('claimStatus')) if c else None
        if not kind or r['status'] in L.TERMINAL:
            continue
        if kind == 'cancel_requested' and (r.get('note') or '') == CANCEL_REQ_NOTE:
            continue
        out.append((no, kind, r['status'], c))
    return out


def apply_cancellations(plan: List[tuple]) -> Dict[str, List[dict]]:
    """plan 적용. 반환 {'cancelled': [행], 'requested': [행]} — 행 = 주문번호·원래상태·출고구분·K번호."""
    from db import qoo10_ledger as L
    res = {'cancelled': [], 'requested': []}
    for no, kind, prev, c in plan:
        info = {'order_no': no, 'prev': prev, 'claim': c.get('claimStatus'),
                'reason': c.get('reason')}
        if kind == 'cancelled':
            if L.transition([no], L.CANCELLED, action='qsm_claim', note='QSM 취소 완료')['moved']:
                res['cancelled'].append(info)
        else:
            L.set_fields([no], action='qsm_claim', note=CANCEL_REQ_NOTE)
            res['requested'].append(info)
    return res


def needs_stop(info: dict) -> bool:
    """이미 물류로 넘어간 주문(출고지시·배송중)의 취소 → 출고 중지/회수 조치 필요."""
    from db import qoo10_ledger as L
    return info.get('prev') in (L.DISPATCHED, L.SHIPPING)
