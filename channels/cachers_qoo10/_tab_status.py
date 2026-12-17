"""① 주문현황 — ledger 조회."""
import pandas as pd
import streamlit as st

from db import qoo10_ledger as L

ROUTE_LABEL = {'KR': '국내', 'JP': '일본', 'UNKNOWN': '미정'}
FLAG_LABEL = {'MATCH': '일치', 'MISMATCH': '경로불일치', 'NEED_MAPPING': 'SKU매핑필요',
              'CONFLICT': '매핑충돌', 'NO_CARRIER': '택배사없음'}
ORDER = [L.COLLECTED, L.HOLD, L.DISPATCHED, L.SHIPPING, L.DELIVERED, L.CANCELLED]


def to_frame(rows):
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    df['출고구분'] = df['route'].map(ROUTE_LABEL).fillna(df['route'])
    df['상태'] = df['status'].map(L.STATUS_LABEL).fillna(df['status'])
    df['분류'] = df['class_flag'].map(FLAG_LABEL).fillna(df['class_flag'])
    cols = {'order_no': '주문번호', 'pack_no': '장바구니', 'carrier': '택배사',
            'product_name': '상품명', 'product_option': '옵션', 'qty': '수량',
            'kse_k_no': 'K번호', 'waybill': '송장', 'last_error': '최근 오류',
            'collected_at': '수집', 'dispatched_at': '출고지시', 'shipped_at': '배송중',
            'delivered_at': '배송완료'}
    df = df.rename(columns=cols)
    keep = ['주문번호', '장바구니', '출고구분', '상태', '분류', '택배사', '상품명', '옵션', '수량',
            'K번호', '송장', '수집', '출고지시', '배송중', '배송완료', '최근 오류']
    return df[[c for c in keep if c in df.columns]]


def render():
    if not L.ensure_schema():
        st.error("주문현황 테이블 준비 실패 (DB 연결 확인)")
        return

    cnt = L.counts()
    cols = st.columns(len(ORDER))
    for c, s in zip(cols, ORDER):
        c.metric(L.STATUS_LABEL[s], cnt.get(s, 0))
    st.caption("진행 중 전체 + 최근 30일 종료(배송완료·취소) 기준")

    f1, f2, f3 = st.columns([1, 3, 1])
    route = f1.selectbox("출고구분", ['전체', '국내', '일본'], key="q10u_st_route")
    statuses = f2.multiselect("상태", ORDER, default=[L.COLLECTED, L.HOLD, L.DISPATCHED, L.SHIPPING],
                              format_func=lambda s: L.STATUS_LABEL[s], key="q10u_st_status")
    days = f3.number_input("최근 N일 수집", min_value=1, max_value=365, value=30, key="q10u_st_days")
    route_code = {'국내': 'KR', '일본': 'JP'}.get(route)
    rows = L.list_orders(route=route_code, statuses=statuses or None, days=int(days), limit=2000)
    df = to_frame(rows)
    if df.empty:
        st.info("조건에 맞는 주문이 없습니다. '📥 주문수집' 탭에서 수집 후 저장하세요.")
    else:
        st.dataframe(df, hide_index=True, width="stretch")
        st.caption(f"{len(df)}건")

    stuck = L.stuck(days=2)
    if stuck:
        with st.expander(f"⏰ 2일 이상 정체 {len(stuck)}건", expanded=False):
            st.dataframe(to_frame(stuck), hide_index=True, width="stretch")
