"""② 주문수집 — QSM 신규주문 → 이중 분류 → ledger 저장."""
import datetime

import pandas as pd
import streamlit as st

from channels import _db_cache as _cache
from channels.cachers_qoo10 import classify as C
from db import qoo10_ledger as L
from qoo10 import api_client as qapi
from utils.timezone import kst_today

CHANNEL_JP = 'qoo10_japan'
CHANNEL_KR = 'cachers_qoo10_kr'
_KEY = 'q10u_collected_rows'


def _fetch(days: int):
    today = kst_today()
    sd = (today - datetime.timedelta(days=days)).strftime('%Y%m%d')
    ed = today.strftime('%Y%m%d')
    sak = qapi.get_sak()
    rows = []
    for stat in (qapi.SHIPPING_STAT_REQUEST, '3'):     # 신규주문 + 배송준비(QSM 수동 전이분)
        rows += qapi.fetch_orders(sak, sd, ed, stat)
    return rows


def render():
    st.caption("QSM 신규주문(배송요청) + 배송준비 상태를 가져와 택배사·상품 매핑으로 국내/일본을 판정합니다. "
               "저장 전까지는 아무 것도 기록되지 않습니다.")
    if not qapi.has_credentials():
        st.error("Qoo10 API 자격증명이 없습니다. 사이드바에서 등록하세요.")
        return

    c1, c2, c3 = st.columns([1, 2, 1])
    days = c1.number_input("최근 N일", min_value=1, max_value=60, value=30, key="q10u_col_days")
    if c2.button("🔄 QSM에서 가져오기", type="primary", width="stretch", key="q10u_col_fetch"):
        with st.spinner("QSM 조회 중..."):
            try:
                st.session_state[_KEY] = _fetch(int(days))
            except Exception as ex:
                st.error(f"API 호출 실패: {ex}")
                return
    if st.session_state.get(_KEY) is not None and c3.button("🗑 지우기", width="stretch",
                                                           key="q10u_col_clear"):
        st.session_state.pop(_KEY, None)
        st.rerun()

    rows = st.session_state.get(_KEY)
    if rows is None:
        return
    if not rows:
        st.success("📭 처리할 신규주문이 없습니다.")
        return

    jp_map = _cache.load_mapping(CHANNEL_JP, active_only=True)
    kr_map = _cache.load_mapping(CHANNEL_KR, active_only=True)
    items = C.classify_orders(rows, jp_map, kr_map)
    s = C.summarize(items)

    m = st.columns(5)
    m[0].metric("가져온 주문", s['total'])
    m[1].metric("국내", s['by_route'].get(C.KR, 0))
    m[2].metric("일본", s['by_route'].get(C.JP, 0))
    m[3].metric("✅ 자동처리 가능", s['by_flag'].get(C.MATCH, 0))
    m[4].metric("⚠️ 보류 예정", s['total'] - s['by_flag'].get(C.MATCH, 0))
    if s['mixed_packs']:
        st.warning(f"한 장바구니에 국내·일본이 섞인 건: {', '.join(s['mixed_packs'])} (각 주문은 자기 경로로 처리)")

    existing = {r['order_no']: r['status'] for r in
                L.list_orders(order_nos=[it.order_no for it in items], limit=5000)}
    df = pd.DataFrame([{
        '주문번호': it.order_no, '장바구니': it.pack_no,
        '출고구분': C.ROUTE_LABEL.get(it.route, it.route), '택배사': it.carrier,
        '분류': C.FLAG_LABEL.get(it.flag, it.flag),
        '현재 상태': L.STATUS_LABEL.get(existing.get(it.order_no), '신규'),
        '상품명': it.product_name, '옵션': it.option,
    } for it in items])
    st.dataframe(df, hide_index=True, width="stretch")

    need_map = [it for it in items if it.flag == C.NEED_MAPPING]
    if need_map:
        st.markdown("##### 🆕 SKU 매핑 필요 — 등록하면 다원 발주서·KSE 전개가 가능해집니다")
        from channels._qoo10_new_mapping import render_unknown_inline_mapping
        render_unknown_inline_mapping([qapi.api_response_to_qsm_dict(it.row) for it in need_map])
    bad = [it for it in items if it.flag in (C.MISMATCH, C.CONFLICT)]
    if bad:
        st.error(f"⚠️ 경로불일치/매핑충돌 {len(bad)}건 — 택배사와 상품 매핑이 서로 다릅니다. "
                 "보류로 저장되며, 어드민 → 🔧 상품 매핑에서 정리 후 다시 수집하면 자동 해제됩니다.")

    if st.button(f"💾 주문현황에 저장 ({len(items)}건)", type="primary", width="stretch",
                 key="q10u_col_save"):
        try:
            res = L.upsert_collected(items)
            st.success(f"저장 완료 — 신규 {res['new']} · 갱신 {res['refreshed']} · "
                       f"이미 진행된 건 유지 {res['kept']}")
            st.session_state.pop(_KEY, None)
        except Exception as ex:
            st.error(f"저장 실패: {ex}")
