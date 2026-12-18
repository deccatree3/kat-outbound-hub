"""통합 채널 주문수집 (UI 없음).

기준은 QSM 배송상태: '신규주문'(상태 2) = 아직 수집 안 된 주문 = 수집 대상.
분류에서 보류(매핑 없음·구성 불완전·경로 불일치 등, 장바구니 단위)가 하나라도 나오면 거기서 중단한다
(배송준비 전환·출고지시 없음). 보류 주문은 신규주문으로 남으므로 매핑 정리 후 다시 누르면 처음부터 재판정.
보류가 없으면 ledger 에 저장한 뒤 그 주문들을 QSM '배송준비'(상태 3)로 바꿔, 다음 수집에 다시 안 들어오게 한다
(SetSellerCheckYN_V2, 발송예정일 = 수집일). 전환 실패 건은 신규주문으로 남아 다음 수집에 다시 들어오지만
ledger 는 주문번호 키라 중복으로 쌓이지 않는다.

출고지시(KSE 배송접수·출고요청서) 대상:
  - QSM 배송준비 전환 확인(qsm_stat 3 이상) → 대상
  - 전환 실패 사유가 '발송기한 경과'(한국 휴일 등으로 기한 지남 → QSM 이 발송예정일 입력 거부) → 전환 없이 대상
    (발송일 미안내·고객 취소 방지 안 됨 표시)
  - 그 밖의 실패(취소요청 중·일시 오류 등) → 제외, 다음 수집 때 재시도
접수·출고요청서 직전 QSM 을 다시 조회해 신규주문/배송준비 목록에서 빠진 주문(취소 등)은 자동 제외.
QSM 에서 직접 배송준비로 바꾼 주문은 수집 때 상태 3 목록에서 확인해 완료 처리.
"""
import datetime
from typing import Dict, List

from channels.cachers_qoo10 import classify as C

CHANNEL_JP = 'qoo10_japan'
CHANNEL_KR = 'cachers_qoo10_kr'
STATS = ('2',)        # 신규주문(배송요청)만 — 수집하면 배송준비로 바뀌어 빠짐
LOOKBACK_DAYS = 30    # QSM API 는 조회기간 필수(없으면 -10001), 90일 이상은 거부(-10002) — 12-18 실조회
CHUNK_DAYS = 89       # 30일이면 1회 조회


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


import re

READY_STATS = ('3', '4', '5')
OPEN_STATS = ('2', '3')
# QSM '발송가능일 경과로 발송예정일 입력 불가' 류 오류 판별 (API 실제 문구는 새 API ID 로 확인 후 보정)
_OVERDUE_RE = re.compile(r'발송가능일|발송예정일|발송기한|경과|지연|発送|overdue|expired|delay|'
                         r'shipping\s*date|ShippingDate|EstShip', re.I)


def is_qsm_ready(row: dict) -> bool:
    """ledger 행이 QSM 배송준비 이상으로 확인됐나."""
    return str(row.get('qsm_stat') or '') in READY_STATS


def ready_state(row: dict) -> str:
    """'ready'(배송준비 확인) / 'overdue'(발송기한 경과로 전환 불가 → 전환 없이 출고) / 'blocked'(그 밖의 실패·미시도)."""
    if is_qsm_ready(row):
        return 'ready'
    if row.get('last_action') == 'qsm_ready' and _OVERDUE_RE.search(str(row.get('last_error') or '')):
        return 'overdue'
    return 'blocked'


def split_ready(rows: List[dict]):
    """(출고지시 대상 = ready+overdue, 제외 = blocked)."""
    ok = [r for r in rows if ready_state(r) != 'blocked']
    return ok, [r for r in rows if ready_state(r) == 'blocked']


def gone_from_qsm(order_nos: List[str], days: int = LOOKBACK_DAYS) -> List[str]:
    """QSM 신규주문·배송준비 목록에 더 이상 없는 주문(취소·이미 처리 등). 조회 실패 시 예외 그대로."""
    if not order_nos:
        return []
    open_now = {str(o.get('orderNo')) for o in fetch_qsm_orders(days, stats=OPEN_STATS)}
    return [o for o in order_nos if str(o) not in open_now]


def exclude_gone(order_nos: List[str]) -> List[str]:
    """출고지시 직전 점검: QSM 에서 빠진 주문을 찾아 ledger 에 사유 기록 후 그 목록 반환."""
    from db import qoo10_ledger as L
    gone = gone_from_qsm(order_nos)
    for o in gone:
        L.record_error(o, 'pre_dispatch_check', 'QSM 신규주문·배송준비 목록에 없음 (취소 등 확인 필요)')
    return gone


def already_collected(order_nos: List[str]) -> Dict[str, str]:
    """ledger 에 이미 있는 주문 → {주문번호: 상태}. 한 번 수집된 주문은 다시 '수집'으로 세지 않는다."""
    from db import qoo10_ledger as L
    if not order_nos:
        return {}
    return {r['order_no']: r['status']
            for r in L.list_orders(order_nos=order_nos, limit=len(order_nos) + 10)}


CARRIER_CHOICES = ('KSE', '佐川急便')   # QSM DeliveryCompany 실제 값(15개월 2,069건 실조회: 이 두 값뿐)


def apply_carrier_override(rows: List[dict]) -> List[dict]:
    """QSM 택배사가 빈 주문에 운영자가 고른 택배사(ledger carrier_override)를 채운 사본 목록."""
    from db import qoo10_ledger as L
    empty = [str(o.get('orderNo')) for o in rows if not str(o.get('DeliveryCompany') or '').strip()]
    if not empty:
        return rows
    ov = {r['order_no']: r.get('carrier_override') for r in L.list_orders(order_nos=empty, limit=len(empty) + 10)
          if r.get('carrier_override')}
    if not ov:
        return rows
    return [dict(o, DeliveryCompany=ov[str(o.get('orderNo'))]) if str(o.get('orderNo')) in ov else o
            for o in rows]


def classify_and_save(rows: List[dict], jp_map=None, kr_map=None) -> Dict:
    """새 주문만 저장(수집). 이미 수집된 주문은 제외하되, 보류 건은 분류만 다시 확인(매핑 고쳐졌으면 해제).
    반환 집계(total/by_route/by_flag)는 새로 수집한 주문 기준."""
    from db import mapping as m
    from db import qoo10_ledger as L
    if jp_map is None:
        jp_map = m.load_for_channel(CHANNEL_JP, active_only=True)
    if kr_map is None:
        kr_map = m.load_for_channel(CHANNEL_KR, active_only=True)
    # 보류 주문은 QSM 배송준비로 안 바꾸므로 신규주문으로 남아 매번 여기서 다시 판정된다(매핑되면 자동 해제).
    rows = apply_carrier_override(rows)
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
        L.set_fields(oks, action='qsm_ready', clear_error=True, qsm_stat='3')
    msg = f"{res.get('code')} {res.get('msg')}" if fails else ''
    for o in fails:
        L.record_error(o, 'qsm_ready', msg)
    return {'ok': len(oks), 'fail': len(fails), 'fail_msg': msg}


def confirm_ready_elsewhere(new_order_nos, days: int = LOOKBACK_DAYS) -> int:
    """전환 미완료로 남은 수집 주문 중, 이번 신규주문 목록에 없는 것(= QSM 에서 직접 배송준비로 바꿨거나
    취소됨)을 QSM 배송준비 목록과 대조해 배송준비면 완료 처리. 처리 건수 반환."""
    from db import qoo10_ledger as L
    pending = [r['order_no'] for r in L.list_orders(statuses=[L.COLLECTED, L.HOLD], limit=5000)
               if not is_qsm_ready(r) and r['order_no'] not in set(new_order_nos)]
    if not pending:
        return 0
    ready_now = {str(o.get('orderNo')) for o in fetch_qsm_orders(days, stats=('3',))}
    hit = [o for o in pending if o in ready_now]
    if hit:
        L.set_fields(hit, action='qsm_ready_seen', clear_error=True, qsm_stat='3')
    return len(hit)


def collect_and_save(days: int = LOOKBACK_DAYS, mark_ready: bool = True) -> Dict:
    """수집 + 저장 + QSM 배송준비 전환(실패 건 재시도 포함).
    반환: total/by_route/by_flag/mixed_packs/new/refreshed/kept/held/ready_ok/ready_fail/ready_msg/ready_seen"""
    from db import qoo10_ledger as L
    rows = fetch_qsm_orders(days)
    summary = classify_and_save(rows)
    # 보류가 하나라도 있으면 여기서 중단(배송준비 전환·출고지시 안 함) → 보류 해결 후 버튼 다시 누르면 처음부터 재판정.
    # 기준 = 지금 QSM 신규주문 목록에 있는 보류 주문(취소 등으로 목록에서 빠진 옛 보류가 계속 막지 않게)
    open_nos = {str(o.get('orderNo')) for o in rows}
    held = [r for r in L.list_orders(statuses=[L.HOLD], limit=2000) if str(r['order_no']) in open_nos]
    if held:
        summary.update(stopped=True, hold_total=len(held))
        return summary
    if mark_ready:
        nos = [str(o.get('orderNo')) for o in rows if o.get('orderNo')]
        # 신규주문으로 남아 있는 건 중 아직 출고지시 전(수집)만 전환 시도 → 지난번 실패분 자동 재시도.
        # 이미 출고지시된 주문(발송기한 경과로 전환 못 한 채 출고지시 → QSM 은 송장 등록 전까지 신규주문)은
        # 다시 시도하지 않는다(실패 알림·오류 기록 반복 방지, 송장 등록 시 배송중으로 넘어감).
        st_map = already_collected(nos)
        nos = [o for o in nos if st_map.get(o) == L.COLLECTED]
        r = mark_ready_in_qsm(nos)
        summary.update(ready_ok=r['ok'], ready_fail=r['fail'], ready_msg=r['fail_msg'])
        try:
            summary['ready_seen'] = confirm_ready_elsewhere(nos, days)
        except Exception:
            summary['ready_seen'] = 0
    return summary
