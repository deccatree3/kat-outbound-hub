"""[캐처스] Qoo10 - 통합 채널 (국내·일본 출고 통합, 주문 ledger 기반).

채널 선택 목록 노출(dashboard CHANNELS 의 cachers_qoo10_unified).
완성·검증 후 CHANNELS 에 올리고 기존 cachers_qoo10_korea / cachers_qoo10_jpn 은 블라인드.

탭
  ① 주문현황  주문수집 버튼(QSM 상태 2·3 → 택배사+상품 분류 → 저장, cron 과 같은 함수)
              + 출고처·주문수집일별 통계 + 세부 주문내역 + 보류 처리(매핑 등록)
  ② 국내 출고 KSE 국내 API 배송접수 → K번호 → 다원 발주서·패킹·부착문서·쉽먼트 라벨
  ③ 일본 출고 KSE 일본 출고요청서(기존 단계 재사용, 일본 주문만 브리프 저장)
위젯 key 는 전부 'q10u_' 접두사(기존 채널 key 충돌 방지).
"""
import streamlit as st


def _render_kse_kr_sidebar():
    from qoo10 import kse_kr_client as kse
    c = kse.load_credentials()
    live_ok, test_ok = bool(c.get('api_key')), bool(c.get('test_api_key'))
    with st.sidebar.expander("🔑 KSE 국내 API-Key", expanded=not (live_ok and test_ok)):
        key = st.text_input(f"실서버 API-Key  {'✅ 등록됨' if live_ok else '❌ 미등록'}", type="password", key="q10u_ksekr_key",
                            value=c.get('api_key') or '',
                            placeholder="kseoms.com 발급 키")
        tkey = st.text_input(f"테스트서버 API-Key  {'✅ 등록됨' if test_ok else '❌ 미등록'}", type="password", key="q10u_ksekr_tkey",
                             value=c.get('test_api_key') or '',
                             placeholder="test.kseoms.com 발급 키")
        srv = st.radio("서버 선택", ["실서버", "테스트서버"], horizontal=True,
                       index=1 if c.get('use_test', True) else 0, key="q10u_ksekr_srv",
                       help="실서버=실제 배송접수(kseoms.com) / 테스트서버=연습 접수(test.kseoms.com)")
        test = srv == "테스트서버"
        if st.button("저장", key="q10u_ksekr_save", width="stretch"):
            if kse.save_credentials_to_db(api_key=key or None, test_api_key=tkey or None, use_test=test):
                st.success("저장됨")
                st.rerun()
            else:
                st.error("저장 실패 (DB 연결 확인)")


def render_page():
    # KSE 일본 OMS 로그인은 통합 채널 화면에서 쓰지 않음(송장은 kse_auto_sync cron 이 DB 값 사용) → 사이드바 제외
    from channels.cachers_qoo10_jpn._stepper import render_credentials_sidebar
    render_credentials_sidebar()
    _render_kse_kr_sidebar()

    # 상단 요약 (QSM 읽기만) — 탭과 무관하게 항상 표시
    from channels.cachers_qoo10.summary import render as render_summary
    render_summary()

    tab_status, tab_kr, tab_jp = st.tabs([
        "📊 주문현황", "🇰🇷 국내 출고", "🇯🇵 일본 출고",
    ])
    with tab_status:
        from channels.cachers_qoo10._tab_status import render
        render()
    with tab_kr:
        from channels.cachers_qoo10._tab_kr import render
        render()
    with tab_jp:
        from channels.cachers_qoo10._tab_jp import render
        render()
