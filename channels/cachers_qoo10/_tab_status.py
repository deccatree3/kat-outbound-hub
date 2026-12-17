"""① 주문현황 — 주문수집(버튼, cron 과 같은 함수) + 출고처·수집일 통계 + 세부 주문내역 + 보류 처리."""
import pandas as pd
import streamlit as st

from db import qoo10_ledger as L

ROUTE_LABEL = {'KR': '국내', 'JP': '일본', 'UNKNOWN': '미정'}
FLAG_LABEL = {'MATCH': '일치', 'MISMATCH': '경로불일치', 'NEED_MAPPING': 'SKU매핑필요',
              'CONFLICT': '매핑충돌', 'NO_CARRIER': '택배사없음'}
STAT_COLS = [L.COLLECTED, L.HOLD, L.DISPATCHED, L.SHIPPING, L.DELIVERED, L.CANCELLED]
ALL_STATUS = STAT_COLS


def to_frame(rows):
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    df['출고처'] = df['route'].map(ROUTE_LABEL).fillna(df['route'])
    df['상태'] = df['status'].map(L.STATUS_LABEL).fillna(df['status'])
    df['분류'] = df['class_flag'].map(FLAG_LABEL).fillna(df['class_flag'])
    df = df.rename(columns={
        'order_no': '주문번호', 'pack_no': '장바구니', 'carrier': '택배사',
        'product_name': '상품명', 'product_option': '옵션', 'qty': '수량',
        'kse_k_no': 'K번호', 'waybill': '송장', 'last_error': '최근 오류',
        'collected_at': '주문수집', 'dispatched_at': '출고지시', 'shipped_at': '배송중',
        'delivered_at': '배송완료'})
    keep = ['주문번호', '장바구니', '출고처', '상태', '주문수집', '출고지시', '배송중', '배송완료',
            '상품명', '옵션', '수량', '택배사', '분류', 'K번호', '송장', '최근 오류']
    return df[[c for c in keep if c in df.columns]]


def _collect_bar():
    from qoo10 import api_client as qapi
    c1, c2, c3 = st.columns([1, 2, 2])
    days = c1.number_input("최근 N일", min_value=1, max_value=60, value=30, key="q10u_col_days",
                           label_visibility="collapsed")
    if c2.button("🔄 주문수집 (QSM)", type="primary", width="stretch", key="q10u_col_fetch",
                 disabled=not qapi.has_credentials(),
                 help="QSM 신규주문·배송준비 주문을 가져와 국내/일본 판정 후 바로 저장합니다."):
        from channels.cachers_qoo10.collect import collect_and_save
        with st.spinner("QSM 조회·저장 중..."):
            try:
                st.session_state['q10u_col_result'] = collect_and_save(int(days))
            except Exception as ex:
                st.session_state['q10u_col_result'] = {'error': str(ex)}
    last = L.last_collected_at()
    c3.caption(f"최근 {int(days)}일 조회 · 마지막 수집: "
               f"{last.strftime('%Y-%m-%d %H:%M') if last else '없음'}  \n"
               "자동 수집(cron)도 같은 방식으로 저장됩니다.")
    res = st.session_state.get('q10u_col_result')
    if res:
        if 'error' in res:
            st.error(f"수집 실패: {res['error']}")
        else:
            st.success(f"가져옴 {res['total']}건 (국내 {res['by_route'].get('KR', 0)} · 일본 "
                       f"{res['by_route'].get('JP', 0)}) → 신규 {res['new']} · 갱신 {res['refreshed']} · "
                       f"진행 중 유지 {res['kept']}" + (f" · ⚠️ 보류 {res['held']}" if res['held'] else ""))


def _stats_table(days: int):
    rows = L.stats_by_day(days)
    if not rows:
        st.info("수집된 주문이 없습니다. 위 '주문수집'을 눌러 주세요.")
        return
    df = pd.DataFrame(rows)
    pv = df.pivot_table(index=['route', 'collected_date'], columns='status', values='n',
                        aggfunc='sum', fill_value=0)
    for s in STAT_COLS:
        if s not in pv.columns:
            pv[s] = 0
    pv = pv[STAT_COLS].reset_index().sort_values(['collected_date', 'route'], ascending=[False, True])
    pv['합계'] = pv[STAT_COLS].sum(axis=1)
    pv['route'] = pv['route'].map(ROUTE_LABEL).fillna(pv['route'])
    pv = pv.rename(columns={'route': '출고처', 'collected_date': '주문수집일',
                            **{s: L.STATUS_LABEL[s] for s in STAT_COLS}})
    if not pv['보류'].any():
        pv = pv.drop(columns=['보류'])
    st.dataframe(pv, hide_index=True, width="stretch")


def _hold_section():
    held = L.list_orders(statuses=[L.HOLD], include_raw=True, limit=2000)
    if not held:
        return
    st.markdown(f"##### ⚠️ 보류 {len(held)}건")
    need_map = [r for r in held if r.get('class_flag') == 'NEED_MAPPING' and r.get('raw_json')]
    other = [r for r in held if r not in need_map]
    if other:
        st.error("택배사와 상품 매핑이 서로 다르거나(경로불일치) 양쪽에 매핑된(매핑충돌) 주문입니다. "
                 "어드민 → 🔧 상품 매핑에서 정리 후 '주문수집'을 다시 누르면 자동 해제됩니다.")
        st.dataframe(to_frame(other), hide_index=True, width="stretch")
    if need_map:
        st.caption("SKU 매핑이 없는 상품입니다. 등록 후 '주문수집'을 다시 누르면 자동 해제됩니다.")
        from qoo10 import api_client as qapi
        from channels._qoo10_new_mapping import render_unknown_inline_mapping
        render_unknown_inline_mapping([qapi.api_response_to_qsm_dict(r['raw_json']) for r in need_map])


def render():
    if not L.ensure_schema():
        st.error("주문현황 테이블 준비 실패 (DB 연결 확인)")
        return
    _collect_bar()
    st.divider()

    f1, f2, f3 = st.columns([1, 3, 1])
    route = f1.selectbox("출고처", ['전체', '국내', '일본'], key="q10u_st_route")
    statuses = f2.multiselect("상태", ALL_STATUS, default=ALL_STATUS,
                              format_func=lambda s: L.STATUS_LABEL[s], key="q10u_st_status")
    days = int(f3.number_input("최근 N일 수집분", min_value=1, max_value=365, value=30,
                               key="q10u_st_days"))

    st.markdown("##### 출고처·주문수집일별 현황")
    _stats_table(days)

    st.markdown("##### 세부 주문내역 (주문번호 단위)")
    rows = L.list_orders(route={'국내': 'KR', '일본': 'JP'}.get(route), statuses=statuses or None,
                         days=days, limit=3000)
    df = to_frame(rows)
    if df.empty:
        st.caption("조건에 맞는 주문이 없습니다.")
    else:
        st.dataframe(df, hide_index=True, width="stretch")
        st.caption(f"{len(df)}건")

    _hold_section()

    stuck = L.stuck(days=2)
    if stuck:
        with st.expander(f"⏰ 2일 이상 진행 없음 {len(stuck)}건", expanded=False):
            st.dataframe(to_frame(stuck), hide_index=True, width="stretch")
