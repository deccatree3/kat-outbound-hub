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


def fetch_qsm_orders(days: int = 30) -> List[dict]:
    from qoo10 import api_client as qapi
    from utils.timezone import kst_today
    today = kst_today()
    sd = (today - datetime.timedelta(days=days)).strftime('%Y%m%d')
    ed = today.strftime('%Y%m%d')
    sak = qapi.get_sak()
    rows: List[dict] = []
    for stat in STATS:
        rows += qapi.fetch_orders(sak, sd, ed, stat)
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


def collect_and_save(days: int = 30) -> Dict:
    """수집 + 저장. 반환: total/by_route/by_flag/mixed_packs/new/refreshed/kept/held"""
    return classify_and_save(fetch_qsm_orders(days))
