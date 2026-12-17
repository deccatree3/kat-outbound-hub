"""[캐처스] Qoo10 - 통합 채널 (국내·일본 출고 통합, 주문 ledger 기반).

개발 중 — 사이드바 미노출. dashboard 에서 URL ?ch=cachers_qoo10_unified 로만 진입.
완성·검증 후 CHANNELS 에 올리고 기존 cachers_qoo10_korea / cachers_qoo10_jpn 은 블라인드.

탭
  ① 주문현황  ledger 조회 (출고구분·상태 필터, 지연)
  ② 주문수집  QSM 신규주문(상태 2·3) → 택배사+상품 이중 분류 → ledger 저장
  ③ 국내 출고 KSE 국내 API 배송접수 → K번호 → 다원 발주서·패킹·부착문서·쉽먼트 라벨
  ④ 일본 출고 KSE 일본 출고요청서(기존 단계 재사용, 일본 주문만 브리프 저장)
위젯 key 는 전부 'q10u_' 접두사(기존 채널 key 충돌 방지).
"""
import streamlit as st


def _render_kse_kr_sidebar():
    from qoo10 import kse_kr_client as kse
    c = kse.load_credentials()
    with st.sidebar.expander("🔑 KSE 국내 API-Key", expanded=not c.get('api_key')):
        st.caption("상태: " + ("✅ 등록됨" if c.get('api_key') else "❌ 미등록")
                   + " · 대상: " + ("🧪 테스트서버" if c.get('use_test', True) else "🚚 실서버"))
        key = st.text_input("API-Key", type="password", key="q10u_ksekr_key",
                            placeholder="KSEOMS 발급 키 (비우면 기존값 유지)")
        test = st.checkbox("테스트서버 사용 (test.kseoms.com)", value=c.get('use_test', True),
                           key="q10u_ksekr_test",
                           help="끄면 실서버(api.kokusai.express)로 실제 배송접수됩니다.")
        if st.button("저장", key="q10u_ksekr_save", width="stretch"):
            if kse.save_credentials_to_db(api_key=key or None, use_test=test):
                st.success("저장됨")
                st.rerun()
            else:
                st.error("저장 실패 (DB 연결 확인)")


def render_page():
    from channels.cachers_qoo10_jpn._stepper import (
        render_credentials_sidebar, render_kse_credentials_sidebar,
    )
    render_credentials_sidebar()
    render_kse_credentials_sidebar()
    _render_kse_kr_sidebar()

    st.warning("🚧 **개발 중인 통합 채널**입니다. 운영은 기존 Qoo10-국내 / Qoo10-일본 채널을 사용하세요. "
               "같은 주문을 두 채널에서 중복 처리하지 마세요.")

    tab_status, tab_collect, tab_kr, tab_jp = st.tabs([
        "📊 주문현황", "📥 주문수집", "🇰🇷 국내 출고", "🇯🇵 일본 출고",
    ])
    with tab_status:
        from channels.cachers_qoo10._tab_status import render
        render()
    with tab_collect:
        from channels.cachers_qoo10._tab_collect import render
        render()
    with tab_kr:
        from channels.cachers_qoo10._tab_kr import render
        render()
    with tab_jp:
        from channels.cachers_qoo10._tab_jp import render
        render()
