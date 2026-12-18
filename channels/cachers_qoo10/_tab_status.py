"""① 주문현황 — 주문수집(버튼, cron 과 같은 함수) + 출고처·수집일 통계 + 세부 주문내역 + 보류 처리."""
import pandas as pd
import streamlit as st

from db import qoo10_ledger as L
from channels.cachers_qoo10._ui import section, tool_row

ROUTE_LABEL = {'KR': '국내', 'JP': '일본', 'UNKNOWN': '미정'}
FLAG_LABEL = {'MATCH': '일치', 'MISMATCH': '경로불일치', 'NEED_MAPPING': 'SKU매핑필요',
              'CONFLICT': '매핑충돌', 'NO_CARRIER': '택배사없음'}
STAT_COLS = [L.COLLECTED, L.HOLD, L.DISPATCHED, L.SHIPPING, L.DELIVERED, L.CANCELLED]
ALL_STATUS = STAT_COLS


DETAIL_COLS = ['주문수집일', '주문일', '주문번호', '장바구니', '출고처', '상태', '발송기한', '발송지연일', 'QSM 배송준비', '출고지시', '배송중',
               '배송완료', '상품명', '옵션', '수량', '택배사', '분류', '송장번호', '비고', '최근 오류']
_TS_COLS = ('주문수집일', '주문일', '출고지시', '배송중', '배송완료')


def to_frame(rows):
    if not rows:
        return pd.DataFrame(columns=DETAIL_COLS)
    df = pd.DataFrame(rows)
    df['출고처'] = df['route'].map(ROUTE_LABEL).fillna(df['route'])
    df['상태'] = df['status'].map(L.STATUS_LABEL).fillna(df['status'])
    df['분류'] = df['class_flag'].map(FLAG_LABEL).fillna(df['class_flag'])
    from channels.cachers_qoo10.collect import ready_state
    df['QSM 배송준비'] = [{'ready': '✅ 완료', 'overdue': '⚠️ 기한경과(전환 안 함)'}.get(ready_state(r), '❌ 미완료')
                        for r in rows]
    # 송장번호: 큐텐에 등록한 값 우선, 없으면 국내 KSE 접수번호(K…) — 국내는 접수번호가 곧 송장번호
    # 발송기한·발송지연일 (결제일 기준, raw_json 있을 때만)
    from channels.cachers_qoo10.summary import ship_delay, _jp_holidays, _parse
    from utils.timezone import kst_today
    hol, today = _jp_holidays(), kst_today()
    dls, lates = [], []
    for r in rows:
        raw = r.get('raw_json') or {}
        pay = _parse(raw.get('PaymentDate')) if isinstance(raw, dict) else None
        shipped = r.get('shipped_at') or _parse(raw.get('ShippingDate') if isinstance(raw, dict) else None)
        if r.get('status') == L.CANCELLED or not pay:
            dls.append(''); lates.append(''); continue
        dl, late, pending = ship_delay(pay, shipped, today, hol)
        dls.append(dl.isoformat())
        lates.append((f"{late}일" + (' (미발송)' if pending else '')) if late else '')
    df['발송기한'], df['발송지연일'] = dls, lates
    df['송장번호'] = df['waybill'].where(df['waybill'].notna() & (df['waybill'] != ''), df['kse_k_no'])
    df = df.rename(columns={
        'order_no': '주문번호', 'pack_no': '장바구니', 'carrier': '택배사',
        'product_name': '상품명', 'product_option': '옵션', 'qty': '수량',
        'last_error': '최근 오류', 'order_date': '주문일', 'note': '비고',
        'collected_at': '주문수집일', 'dispatched_at': '출고지시', 'shipped_at': '배송중',
        'delivered_at': '배송완료'})
    for c in _TS_COLS:
        if c in df.columns:
            df[c] = pd.to_datetime(df[c], errors='coerce').dt.strftime('%Y-%m-%d %H:%M').fillna('')
    return df[[c for c in DETAIL_COLS if c in df.columns]]


def _collect_bar():
    from qoo10 import api_client as qapi
    reissued = qapi.is_reissued_key()
    # 새 API ID 전에는 버튼만 잠금(안내는 도움말로 — 상단 경고 배너는 사용자 요청으로 제거 2026-12-18)
    c2, _ = st.columns([2, 3])
    if c2.button("🔄 주문수집 (QSM)", type="primary", width="stretch", key="q10u_col_fetch",
                 disabled=not (qapi.has_credentials() and reissued)):
        from channels.cachers_qoo10.collect import collect_and_save
        with st.spinner("QSM 조회·저장 중..."):
            try:
                st.session_state['q10u_col_result'] = collect_and_save()
            except Exception as ex:
                st.session_state['q10u_col_result'] = {'error': str(ex)}
    res =st.session_state.get('q10u_col_result')
    if res:
        if 'error' in res:
            st.error(f"수집 실패: {res['error']}")
        else:
            msg = (f"새로 수집 {res['total']}건 (국내 {res['by_route'].get('KR', 0)} · "
                   f"일본 {res['by_route'].get('JP', 0)})")
            if res.get('already'):
                msg += f" · 이미 수집된 주문 {res['already']}건 제외"
            if res.get('held'):
                msg += f" · ⚠️ 보류 {res['held']}건"
            if res.get('released'):
                msg += f" · 보류 해제 {res['released']}건"
            st.success(msg)
            if res.get('ready_fail'):
                st.warning(f"QSM 배송준비 전환 실패 {res['ready_fail']}건 (성공 {res.get('ready_ok', 0)}건) — "
                           f"{res.get('ready_msg', '')}  \n실패 건은 다음 주문수집 때 전환을 다시 시도합니다 "
                           "(대시보드에는 이미 수집됨으로 남아 중복되지 않음).")
            elif res.get('ready_ok'):
                st.caption(f"QSM 배송준비 전환 {res['ready_ok']}건 완료")
            if res.get('ready_seen'):
                st.caption(f"QSM 에서 이미 배송준비로 바뀐 주문 {res['ready_seen']}건 확인 → 출고지시 가능")


def _stats_table(days: int):
    cols = ['수집날짜', '출고처', '수집', '출고지시', '배송중', '배송완료', '취소']
    rows = L.stats_by_day(days)
    if rows:
        df = pd.DataFrame(rows)
        df['route'] = df['route'].map(ROUTE_LABEL).fillna(df['route'])
        df = df.rename(columns={'route': '출고처', 'collected_date': '수집날짜', 'collected': '수집',
                                'dispatched': '출고지시', 'shipping': '배송중', 'delivered': '배송완료',
                                'cancelled': '취소'})[cols]
    else:
        df = pd.DataFrame(columns=cols)
    st.dataframe(df, hide_index=True, width="stretch")


def _hold_section():
    held = L.list_orders(statuses=[L.HOLD], include_raw=True, limit=2000)
    if not held:
        return
    section(f"⚠️ 보류 {len(held)}건")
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
    section("주문수집/출고지시")
    _collect_bar()


def render_reports():
    """일별 현황 · 세부 주문내역 · 보류 · 정체 (출고 작업 아래)."""
    _daily_section()
    _detail_section()

    _hold_section()

    stuck = L.stuck(days=2)
    if stuck:
        with st.expander(f"⏰ 2일 이상 진행 없음 {len(stuck)}건", expanded=False):
            st.dataframe(to_frame(stuck), hide_index=True, width="stretch")


@st.fragment
def _daily_section():
    """일별 현황 — 독립 구역(fragment): 여기 조회 버튼은 이 섹션만 다시 그림."""
    section("일별 현황")
    if 'q10u_stat_days_applied' not in st.session_state:
        st.session_state['q10u_stat_days_applied'] = 30
    with tool_row():
        draft = st.number_input("기간 (최근 N일)", min_value=1, max_value=365,
                                value=st.session_state['q10u_stat_days_applied'],
                                key="q10u_stat_days_input", width=180)
        if st.button("조회", key="q10u_stat_go"):
            st.session_state['q10u_stat_days_applied'] = int(draft)
    stat_days = int(st.session_state['q10u_stat_days_applied'])
    _stats_table(stat_days)


@st.fragment
def _detail_section():
    """세부 주문내역 — 독립 구역(fragment): 필터 변경은 이 섹션만 다시 그림."""
    section("세부 주문내역")
    f1, f2, f3 = st.columns([1, 3, 1])
    route = f1.selectbox("출고처", ['전체', '국내', '일본'], key="q10u_st_route")
    statuses = f2.multiselect("상태", ALL_STATUS, default=ALL_STATUS,
                              format_func=lambda s: L.STATUS_LABEL[s], key="q10u_st_status")
    days = int(f3.number_input("기간 (최근 N일)", min_value=1, max_value=365, value=30,
                               key="q10u_st_days"))
    rows = L.list_orders(route={'국내': 'KR', '일본': 'JP'}.get(route), statuses=statuses or None,
                         days=days, limit=3000, include_raw=True)
    df = to_frame(rows)
    st.dataframe(df, hide_index=True, width="stretch")
    st.caption(f"{len(df)}건")
