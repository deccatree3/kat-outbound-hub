"""④ 일본 출고 — KSE 일본 출고요청서 (기존 단계 재사용).

ledger 의 일본 주문만으로 detail/brief 를 만들어 브리프에 저장 → 기존 _step2(출고요청서 생성),
_step3(업로드 안내) 그대로 사용. 송장 등록은 기존 자동 동기화(kse_auto_sync)가 브리프 기준 처리.
일본 주문만 브리프에 담으므로 '국내 주문이 브리프에 섞여 KSE 지연으로 오보'되는 문제가 없다.
"""
import pandas as pd
import streamlit as st

from db import qoo10_ledger as L
from qoo10 import api_client as qapi
from qoo10 import generator as qgen
from utils.timezone import kst_today

_ORDERS = 'q10u_jp_orders'
_SESSION_KEYS = ('qoo10_detail_bytes', 'qoo10_detail_name', 'qoo10_brief_bytes',
                 'qoo10_brief_name', 'qoo10_brief_id', _ORDERS)


def _clear():
    for k in _SESSION_KEYS:
        st.session_state.pop(k, None)


def render():
    if st.session_state.get(_ORDERS):
        orders = st.session_state[_ORDERS]
        st.info(f"작업 중: 일본 주문 {len(orders)}건 · 브리프 #{st.session_state.get('qoo10_brief_id')}")
        from channels.cachers_qoo10_jpn._stepper import (
            _step2_outbound_generate, _step3_oms_upload_guide,
        )
        _step2_outbound_generate()
        st.divider()
        _step3_oms_upload_guide()
        st.divider()
        c1, c2 = st.columns(2)
        if c1.button("✅ KSE 일본 OMS 업로드 완료 → 출고지시 처리", type="primary",
                     width="stretch", key="q10u_jp_done"):
            res = L.transition(orders, L.DISPATCHED, action='jp_outbound',
                               brief_id=st.session_state.get('qoo10_brief_id'))
            st.success(f"출고지시 {len(res['moved'])}건 (이미 처리 {len(res['skipped'])}건). "
                       "송장은 자동 동기화가 등록합니다.")
            _clear()
        if c2.button("↩ 작업 취소 (브리프는 남음)", width="stretch", key="q10u_jp_cancel"):
            _clear()
            st.rerun()
        return

    rows = L.list_orders(route='JP', statuses=[L.COLLECTED], include_raw=True, limit=2000)
    held = L.list_orders(route='JP', statuses=[L.HOLD], limit=2000)
    if held:
        st.warning(f"⚠️ 보류 {len(held)}건은 제외됩니다 (📊 주문현황에서 확인).")
    if not rows:
        st.caption("출고요청 대기 중인 일본 주문이 없습니다. (📊 주문현황 탭에서 주문수집 후 표시)")
        return

    df = pd.DataFrame([{'포함': True, '주문번호': r['order_no'], '장바구니': r['pack_no'],
                        '상품명': r['product_name'], '옵션': r['product_option'], '수량': r['qty']}
                       for r in rows])
    edited = st.data_editor(df, hide_index=True, width="stretch",
                            disabled=['주문번호', '장바구니', '상품명', '옵션', '수량'], key="q10u_jp_pick")
    picked = set(edited.loc[edited['포함'], '주문번호'].astype(str))
    sel = [r for r in rows if str(r['order_no']) in picked]

    c1, c2 = st.columns(2)
    wd = c1.date_input("작업일", value=kst_today(), key="q10u_jp_wd")
    seq = c2.number_input("차수", min_value=1, max_value=50,
                          value=int(qgen.next_brief_sequence(wd) or 1), key="q10u_jp_seq")
    if st.button(f"📝 출고요청서 작업 시작 ({len(sel)}건)", type="primary", width="stretch",
                 key="q10u_jp_start", disabled=not sel):
        api_orders = [r['raw_json'] for r in sel if r.get('raw_json')]
        ts = wd.strftime('%Y%m%d')
        brief = qapi.build_brief_csv_bytes(api_orders)
        brief_name = f"API_DeliveryManagement_brief_{ts}_{int(seq)}.csv"
        bid = qgen.save_pending_brief(brief, brief_name, len(api_orders),
                                      work_date=wd, sequence=int(seq))
        if not bid:
            st.error("브리프 저장 실패 (DB 연결 확인)")
            return
        st.session_state.update({
            'qoo10_detail_bytes': qapi.build_detail_csv_bytes(api_orders),
            'qoo10_detail_name': f"API_DeliveryManagement_detail_{ts}_{int(seq)}.csv",
            'qoo10_brief_bytes': brief, 'qoo10_brief_name': brief_name,
            'qoo10_brief_id': bid, _ORDERS: [str(r['order_no']) for r in sel],
        })
        st.rerun()
