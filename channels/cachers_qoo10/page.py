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


def _key_check(api_key: str, user_id: str = '', password: str = ''):
    """키로 QSM 읽기 1회(신규주문 조회) — (ok, 메시지). 저장 전 검증용.
    새 API Key(100자 미만)는 QSM ID·비밀번호로 인증키를 발급받아 조회(get_sak 와 같은 방식)."""
    import datetime

    from qoo10 import api_client as qapi
    try:
        e = datetime.date.today() + datetime.timedelta(days=1)
        s = e - datetime.timedelta(days=7)
        import json

        import requests
        try:
            sak = qapi.issue_sak(api_key, user_id, password) if qapi.is_reissued_key(api_key) else api_key
        except Exception as ex:
            return False, str(ex)
        r = requests.get(qapi.BASE_URL, params={
            'v': '1.0', 'returnType': 'json', 'method': 'ShippingBasic.GetShippingInfo_v2', 'key': sak,
            'ShippingStat': '2', 'search_Sdate': s.strftime('%Y%m%d'), 'search_Edate': e.strftime('%Y%m%d')},
            timeout=30)
        d = json.loads(r.text)
        code = d.get('ResultCode')
        if code is None:
            return False, '큐텐이 키를 인식하지 못함(형식·값 확인)'
        return str(code) == '0', f"{code} {d.get('ResultMsg') or ''}".strip()
    except Exception as ex:
        return False, f"{type(ex).__name__}: {ex}"


def _render_qoo10_sidebar():
    """Qoo10 API-Key — KSE 국내 키와 같은 형태(등록 상태 표시 + 저장된 키 채움 + 저장).
    저장 전 새 키로 QSM 읽기 1회 검증, 실패하면 저장 안 함(기존 채널·자동 송장등록도 같은 키를 쓰므로)."""
    import os

    from qoo10 import api_client as qapi
    db = qapi.load_credentials_from_db() or {}
    db_key = db.get('api_key') or ''
    db_uid, db_pw = db.get('user_id') or '', db.get('password') or ''
    eff_key = qapi.load_credentials().get('api_key') or ''
    state = '✅ 등록됨' if db_key else '❌ 미등록'
    with st.sidebar.expander("🔑 Qoo10 API-Key", expanded=not (db_key and db_uid and db_pw)):
        key = st.text_input(f"API-Key  {state}", type="password", key="q10u_qoo10_key",
                            value=db_key, placeholder="QSM 발급 API-Key")
        uid = st.text_input(f"QSM ID  {'✅ 등록됨' if db_uid else '❌ 미등록'}", key="q10u_qoo10_uid",
                            value=db_uid, placeholder="QSM 로그인 아이디")
        pw = st.text_input(f"QSM 비밀번호  {'✅ 등록됨' if db_pw else '❌ 미등록'}", type="password",
                           key="q10u_qoo10_pw", value=db_pw, placeholder="QSM 로그인 비밀번호")
        prev = qapi.load_prev_key()
        if prev:
            st.text_input("이전 API-Key (보관용 · 복사만)", type="password", value=prev, key="q10u_qoo10_prev",
                          help="운영 키를 바꿀 때 자동 보관된 이전 키. 여기서 수정해도 저장되지 않습니다.")
        if eff_key and eff_key != db_key:
            src = '환경변수' if os.environ.get('QOO10_API_KEY') else 'Streamlit secrets'
            st.caption(f"⚠️ 현재 {src}의 키가 우선 적용 중 — 여기 저장한 값은 그쪽을 지워야 반영됩니다.")
        if st.button("저장", key="q10u_qoo10_save", width="stretch"):
            new = (key or '').strip()
            new_uid, new_pw = (uid or '').strip(), (pw or '').strip()
            if not new:
                st.error("API-Key 를 입력하세요")
            elif (new, new_uid, new_pw) == (db_key, db_uid, db_pw):
                st.info("변경 없음")
            else:
                ok, msg = (True, '') if new == db_key else _key_check(new, new_uid, new_pw)
                if not ok:
                    # 운영 키는 그대로 두고 새 키는 시험용 칸에 저장(사용 방식 확인용), ID·비번은 저장
                    qapi.save_credentials_to_db(user_id=new_uid or None, password=new_pw or None)
                    if qapi.save_pending_key(new):
                        st.warning(f"새 API-Key 로 바로 조회되지 않아({msg}) 시험용으로 따로 저장했습니다. "
                                   "기존 키로 계속 운영하면서 사용 방식을 확인합니다.")
                    else:
                        st.error("저장 실패 (DB 연결 확인)")
                elif qapi.save_credentials_to_db(api_key=new, user_id=new_uid or None, password=new_pw or None):
                    st.success("저장 완료")
                    st.rerun()
                else:
                    st.error("저장 실패 (DB 연결 확인)")


def render_page():
    # KSE 일본 OMS 로그인은 통합 채널 화면에서 쓰지 않음(송장은 kse_auto_sync cron 이 DB 값 사용) → 사이드바 제외
    _render_qoo10_sidebar()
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
