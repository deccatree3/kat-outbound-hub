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


def briefed_keys(limit: int = 100) -> dict:
    """이전 브리프(=출고요청서 작업, 완료분 포함)에 들어간 주문번호·장바구니번호 → 브리프 id.
    기존 일본 채널 주문수집 중복감지와 같은 기준(최근 100개, 주문번호 OR 장바구니번호).
    QSM 은 송장 등록 전까지 신규주문으로 남아 재수집되므로, 이미 출고요청서에 넣은 주문을 거른다."""
    out = {}
    try:
        for pb in qgen.list_pending_briefs(include_consumed=True, limit=limit):
            try:
                content, _ = qgen.load_pending_brief(pb['id'])
                for r in qgen.parse_qsm_csv(content):
                    for k in (str(r.get('주문번호') or '').strip(), str(r.get('장바구니번호') or '').strip()):
                        if k:
                            out.setdefault(k, pb['id'])
            except Exception:
                continue
    except Exception:
        pass
    return out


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
    # 대상 = 배송준비 확인 + 발송기한 경과(전환 불가) / 그 밖의 전환 실패는 제외
    from channels.cachers_qoo10.collect import split_ready, ready_state, exclude_gone
    rows, not_ready = split_ready(rows)
    if not_ready:
        st.warning(f"⚠️ QSM 배송준비 전환에 실패한 주문 {len(not_ready)}건은 출고요청서 대상에서 제외됩니다 "
                   "(취소요청 중·일시 오류 등). 다음 주문수집 때 다시 전환을 시도합니다.")
        st.dataframe(pd.DataFrame([{'주문번호': r['order_no'], '장바구니': r.get('pack_no'),
                                     '상품명': r.get('product_name'), '사유': r.get('last_error') or ''}
                                    for r in not_ready]), hide_index=True)
    held = L.list_orders(route='JP', statuses=[L.HOLD], limit=2000)
    if held:
        st.warning(f"⚠️ 보류 {len(held)}건은 제외됩니다 (📊 주문현황에서 확인).")
    if not rows:
        st.caption("출고요청 대기 중인 일본 주문이 없습니다. (📊 주문현황 탭에서 주문수집 후 표시)")
        return

    prev = briefed_keys()

    def _dup(r):
        return prev.get(str(r['order_no'])) or prev.get(str(r['pack_no'] or ''))

    dups = [r for r in rows if _dup(r)]
    if dups:
        st.error(f"⚠️ 이미 출고요청서에 들어간 주문 {len(dups)}건 — 중복 출고요청 방지를 위해 선택 해제했습니다. "
                 "QSM 에 송장이 아직 없어 신규주문으로 다시 들어온 건입니다. 재발행이 필요할 때만 체크하세요.")
    df = pd.DataFrame([{'포함': not _dup(r), '주문번호': r['order_no'], '장바구니': r['pack_no'],
                        '중복': f"브리프 #{_dup(r)}" if _dup(r) else '',
                        '비고': '⚠️ 기한경과 — 발송일 미안내·취소방지 안 됨' if ready_state(r) == 'overdue' else '',
                        '상품명': r['product_name'], '옵션': r['product_option'], '수량': r['qty']}
                       for r in rows])
    edited = st.data_editor(df, hide_index=True, width="stretch",
                            disabled=['주문번호', '장바구니', '중복', '비고', '상품명', '옵션', '수량'],
                            key="q10u_jp_pick")
    picked = set(edited.loc[edited['포함'], '주문번호'].astype(str))
    sel = [r for r in rows if str(r['order_no']) in picked]

    c1, c2 = st.columns(2)
    wd = c1.date_input("작업일", value=kst_today(), key="q10u_jp_wd")
    seq = c2.number_input("차수", min_value=1, max_value=50,
                          value=int(qgen.next_brief_sequence(wd) or 1), key="q10u_jp_seq")
    if st.button(f"📝 출고요청서 작업 시작 ({len(sel)}건)", type="primary", width="stretch",
                 key="q10u_jp_start", disabled=not sel):
        try:
            with st.spinner("QSM 주문 상태 재확인 중..."):
                gone = set(exclude_gone([str(r['order_no']) for r in sel]))
        except Exception as ex:
            st.error(f"QSM 재확인 실패 — 출고요청서를 만들지 않았습니다: {ex}")
            return
        if gone:
            st.warning(f"⚠️ QSM 신규주문·배송준비 목록에 없는 주문 {len(gone)}건(취소 등)을 제외했습니다: "
                       + ', '.join(sorted(gone)))
            sel = [r for r in sel if str(r['order_no']) not in gone]
            if not sel:
                return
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
