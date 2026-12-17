"""통합 채널 주문수집 (UI 없음).

기준은 QSM 배송상태: '신규주문'(상태 2) = 아직 수집 안 된 주문 = 수집 대상.
수집하면 ledger 에 저장한 뒤 그 주문들을 QSM '배송준비'(상태 3)로 바꿔, 다음 수집에 다시 안 들어오게 한다
(SetSellerCheckYN_V2, 발송예정일 = 수집일). 전환 실패 건은 신규주문으로 남아 다음 수집에 다시 들어오지만
ledger 는 주문번호 키라 중복으로 쌓이지 않는다.
"""
import datetime
from typing import Dict, List

from channels.cachers_qoo10 import classify as C

CHANNEL_JP = 'qoo10_japan'
CHANNEL_KR = 'cachers_qoo10_kr'
STATS = ('2',)        # 신규주문(배송요청)만 — 수집하면 배송준비로 바뀌어 빠짐
LOOKBACK_DAYS = 60    # QSM API 는 조회기간 필수 → 미처리 신규주문을 전부 덮을 만큼 넉넉히
CHUNK_DAYS = 30       # 기간 제한 대비 분할 조회


def fetch_qsm_orders(days: int = LOOKBACK_DAYS, stats=STATS) -> List[dict]:
    """QSM 의 신규주문·배송준비 주문 전부(최근 days 일, 30일 단위 분할). 주문번호 중복 제거.
    stats: 조회할 QSM 배송상태 (기본 2·3, 신규주문만이면 ('2',))."""
    from qoo10 import api_client as qapi
    from utils.timezone import kst_today
    end = kst_today() + datetime.timedelta(days=1)
    start = kst_today() - datetime.timedelta(days=days)
    sak = qapi.get_sak()
    seen, rows = set(), []
    cur = start
    while cur < end:
        nxt = min(cur + datetime.timedelta(days=CHUNK_DAYS), end)
        for stat in stats:
            for o in qapi.fetch_orders(sak, cur.strftime('%Y%m%d'), nxt.strftime('%Y%m%d'), stat):
                k = str(o.get('orderNo'))
                if k not in seen:
                    seen.add(k)
                    rows.append(o)
        cur = nxt
    return rows


def already_collected(order_nos: List[str]) -> Dict[str, str]:
    """ledger 에 이미 있는 주문 → {주문번호: 상태}. 한 번 수집된 주문은 다시 '수집'으로 세지 않는다."""
    from db import qoo10_ledger as L
    if not order_nos:
        return {}
    return {r['order_no']: r['status']
            for r in L.list_orders(order_nos=order_nos, limit=len(order_nos) + 10)}


def classify_and_save(rows: List[dict], jp_map=None, kr_map=None) -> Dict:
    """새 주문만 저장(수집). 이미 수집된 주문은 제외하되, 보류 건은 분류만 다시 확인(매핑 고쳐졌으면 해제).
    반환 집계(total/by_route/by_flag)는 새로 수집한 주문 기준."""
    from db import mapping as m
    from db import qoo10_ledger as L
    if jp_map is None:
        jp_map = m.load_for_channel(CHANNEL_JP, active_only=True)
    if kr_map is None:
        kr_map = m.load_for_channel(CHANNEL_KR, active_only=True)
    items = C.classify_orders(rows, jp_map, kr_map)
    prev = already_collected([it.order_no for it in items])
    new_items = [it for it in items if it.order_no not in prev]
    recheck = [it for it in items if prev.get(it.order_no) == L.HOLD]
    summary = C.summarize(new_items)
    to_save = new_items + recheck
    summary.update(L.upsert_collected(to_save) if to_save else {'new': 0, 'refreshed': 0, 'kept': 0})
    summary['held'] = sum(1 for it in new_items if not it.auto_ok)
    summary['already'] = len(prev)
    summary['released'] = sum(1 for it in recheck if it.auto_ok)
    return summary


def mark_ready_in_qsm(order_nos: List[str]) -> Dict:
    """수집한 주문을 QSM 배송준비로 전환하고 결과를 ledger 에 기록.
    반환: {'ok': n, 'fail': n, 'fail_msg': 대표 실패사유}"""
    from qoo10 import api_client as qapi
    from db import qoo10_ledger as L
    from utils.timezone import kst_today
    if not order_nos:
        return {'ok': 0, 'fail': 0, 'fail_msg': ''}
    try:
        res = qapi.set_seller_check_yn(qapi.get_sak(), order_nos, kst_today().strftime('%Y%m%d'))
    except Exception as ex:
        for o in order_nos:
            L.record_error(o, 'qsm_ready', str(ex))
        return {'ok': 0, 'fail': len(order_nos), 'fail_msg': str(ex)[:200]}
    fails = [x for x in res.get('fail_order_nos', '').split(',') if x]
    oks = [o for o in order_nos if o not in set(fails)]
    if oks:
        L.set_fields(oks, action='qsm_ready', qsm_stat='3')
    msg = f"{res.get('code')} {res.get('msg')}" if fails else ''
    for o in fails:
        L.record_error(o, 'qsm_ready', msg)
    return {'ok': len(oks), 'fail': len(fails), 'fail_msg': msg}


def collect_and_save(days: int = LOOKBACK_DAYS, mark_ready: bool = True) -> Dict:
    """수집 + 저장 + QSM 배송준비 전환.
    반환: total/by_route/by_flag/mixed_packs/new/refreshed/kept/held/ready_ok/ready_fail/ready_msg"""
    rows = fetch_qsm_orders(days)
    summary = classify_and_save(rows)
    if mark_ready:
        r = mark_ready_in_qsm([str(o.get('orderNo')) for o in rows if o.get('orderNo')])
        summary.update(ready_ok=r['ok'], ready_fail=r['fail'], ready_msg=r['fail_msg'])
    return summary
