"""통합 채널 주문수집 (UI 없음) — 수기 버튼과 자동(cron)이 같은 함수를 쓴다.

QSM 신규주문(상태 2) + 배송준비(상태 3) 조회 → 택배사+상품 이중 분류 → ledger 저장.
이미 진행된 주문(출고지시 이후)은 저장해도 상태가 바뀌지 않는다(qoo10_ledger.upsert_collected).
"""
import datetime
from typing import Dict, List

from channels.cachers_qoo10 import classify as C

CHANNEL_JP = 'qoo10_japan'
CHANNEL_KR = 'cachers_qoo10_kr'
STATS = ('2', '3')    # 신규주문(배송요청) + 배송준비(QSM 수동 전이분)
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


def classify_and_save(rows: List[dict], jp_map=None, kr_map=None) -> Dict:
    from db import mapping as m
    from db import qoo10_ledger as L
    if jp_map is None:
        jp_map = m.load_for_channel(CHANNEL_JP, active_only=True)
    if kr_map is None:
        kr_map = m.load_for_channel(CHANNEL_KR, active_only=True)
    items = C.classify_orders(rows, jp_map, kr_map)
    summary = C.summarize(items)
    summary.update(L.upsert_collected(items) if items else {'new': 0, 'refreshed': 0, 'kept': 0})
    summary['held'] = sum(1 for it in items if not it.auto_ok)
    return summary


def collect_and_save(days: int = LOOKBACK_DAYS) -> Dict:
    """수집 + 저장. 반환: total/by_route/by_flag/mixed_packs/new/refreshed/kept/held"""
    return classify_and_save(fetch_qsm_orders(days))
