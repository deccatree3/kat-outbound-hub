"""
KAT/NN Outbound Hub — 캐처스/네뉴 출고 통합 대시보드.

채널별 페이지를 좌측 셀렉터로 디스패치. 각 채널은 channels/<id>/page.py 에서
render_page()를 export.
"""
import os

import streamlit as st


st.set_page_config(
    page_title="KAT/NN Outbound Hub",
    page_icon="📤",
    layout="wide",
)

# Streamlit Cloud secrets → env 변수 승격 (db/pg.py 가 DATABASE_URL 환경변수 우선)
try:
    if hasattr(st, "secrets"):
        for key in ("DATABASE_URL", "QOO10_API_KEY", "QOO10_USER_ID", "QOO10_PASSWORD"):
            if key in st.secrets and not os.environ.get(key):
                os.environ[key] = str(st.secrets[key])
except Exception:
    pass


st.title("📤 KAT/NN Outbound Hub")
st.caption("캐처스/네뉴 출고 통합")

# 채널 레지스트리. status는 사용자에게 표시되는 진행도. 'render'가 있으면 dispatch 가능.
CHANNELS = {
    "domestic":              {"label": "[네뉴+캐처스] 일반판매",   "brand": "네뉴/캐처스", "status": "✅ 운영"},
    "cachers_qoo10_korea":   {"label": "[캐처스] Qoo10-국내",      "brand": "캐처스",      "status": "✅ 운영 (분리 — 국내 출고 흐름)"},
    "cachers_qoo10_jpn":     {"label": "[캐처스] Qoo10-일본",      "brand": "캐처스",      "status": "✅ 운영 (분리 — 일본 출고 흐름)"},
    "nenu_rocketgrowth":     {"label": "[네뉴] 로켓그로스",        "brand": "네뉴",        "status": "✅ 운영 (자매 이전)"},
    "cachers_rocketgrowth":  {"label": "[캐처스] 로켓그로스",      "brand": "캐처스",      "status": "✅ 운영 (자매 이전)"},
    "cachers_makers":        {"label": "[캐처스] 메이커스",        "brand": "캐처스",      "status": "✅ 운영"},
    "nenu_manual":           {"label": "[네뉴] 수기주문",          "brand": "네뉴",        "status": "메뉴만"},
    "cachers_manual":        {"label": "[캐처스] 수기주문",        "brand": "캐처스",      "status": "메뉴만"},
    # qoo10_japan / cachers_qoo10_kr 은 분리 채널 안에서 내부 dispatch.
    # 사이드바에서는 숨김. dispatch elif 는 유지 (직접 navigation 시 호환).
    # cachers_qoo10 (통합) 은 분리 채널로 대체 — 사이드바 숨김 (직접 navigation 시 호환).
}

# 사이드바에 안 보이는 개발 중 채널 — URL ?ch=<key> 로만 진입 (검증 후 CHANNELS 로 이동).
HIDDEN_CHANNELS = {
    "cachers_qoo10_unified": {"label": "[캐처스] Qoo10 - 통합", "brand": "캐처스",
                              "status": "🚧 개발 중 (URL 진입 전용)"},
}

ADMIN_PAGES = {
    "daone_combined": {"label": "🗂 통합 발주서", "desc": "채널별 저장 batch 모아 1개 다원 xlsx 다운로드"},
    "mapping": {"label": "🔧 상품 매핑", "desc": "전 채널 매핑 통합 관리 (조회/편집/삭제)"},
    "rocketgrowth_master": {"label": "📋 로켓그로스 마스터", "desc": "WMS상품 + 쿠팡상품 마스터 다운로드/업로드 (전체 교체)"},
}

# ─── Sidebar ───
st.sidebar.title("🚚 출고 작업")
selected = st.sidebar.selectbox(
    "채널 선택",
    options=list(CHANNELS.keys()),
    format_func=lambda k: CHANNELS[k]['label'],
)

_hidden_ch = st.query_params.get("ch")
if _hidden_ch in HIDDEN_CHANNELS:
    selected = _hidden_ch
    st.sidebar.info(f"🔒 숨김 채널 보는 중: {HIDDEN_CHANNELS[_hidden_ch]['label']}  \n"
                    "다른 채널로 가려면 주소의 `?ch=...` 를 지우세요.")

st.sidebar.markdown("---")
st.sidebar.markdown("**⚙️ 관리**")
admin_selected = st.sidebar.radio(
    "관리 페이지",
    options=['(없음)'] + list(ADMIN_PAGES.keys()),
    format_func=lambda k: '— 채널 페이지 보기 —' if k == '(없음)' else ADMIN_PAGES[k]['label'],
    label_visibility='collapsed',
)

st.sidebar.markdown("---")
st.sidebar.caption("이 프로젝트는 출고 일 전담. 일본 KSE 물류비/재고 분석은 별도 프로젝트(`kat-kse-3pl-japan`).")

# ─── Main 디스패치 ───
if admin_selected != '(없음)':
    page = ADMIN_PAGES[admin_selected]
    st.subheader(page['label'])
    st.caption(page['desc'])
    if admin_selected == 'daone_combined':
        from admin.daone_combined.page import render_page
        render_page()
    elif admin_selected == 'mapping':
        from admin.mapping.page import render_page
        render_page()
    elif admin_selected == 'rocketgrowth_master':
        from admin.rocketgrowth_master.page import render_page
        render_page()
else:
    ch = CHANNELS.get(selected) or HIDDEN_CHANNELS[selected]
    st.subheader(f"{ch['label']}")
    st.caption(f"화주: {ch['brand']} · 상태: {ch['status']}")

    if selected == "cachers_qoo10_unified":
        from channels.cachers_qoo10.page import render_page
        render_page()
    elif selected == "cachers_qoo10_korea":
        from channels.cachers_qoo10_korea.page import render_page
        render_page()
    elif selected == "cachers_qoo10_jpn":
        from channels.cachers_qoo10_jpn.page import render_page
        render_page()
    elif selected == "domestic":
        from channels.domestic.page import render_page
        render_page()
    elif selected == "cachers_qoo10_kr":
        from channels.cachers_qoo10_kr.page import render_page
        render_page()
    elif selected == "cachers_makers":
        from channels.cachers_makers.page import render_page
        render_page()
    elif selected in ("nenu_rocketgrowth", "cachers_rocketgrowth"):
        from channels.rocketgrowth.page import render_page
        brand = 'nenu' if selected == "nenu_rocketgrowth" else 'cachers'
        render_page(brand)
    else:
        st.info(
            "📋 이 채널은 아직 구현되지 않았습니다. \n\n"
            "단계별 로드맵은 `CLAUDE.md` 참고."
        )
