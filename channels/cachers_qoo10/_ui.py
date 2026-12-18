"""통합 채널 섹션 제목 — 모든 섹션이 같은 높이·간격: 제목(왼쪽) + 오른쪽 도구 줄 + 전체 폭 색 밑줄.

    right = section_header("요약")          # 오른쪽 칸(가로 배치, 제목 글자 아래선에 맞춤)
    with right:
        st.caption("QSM 기준 …")
        refresh_button("q10u_sum_refresh")
"""
import streamlit as st

ACCENT = '#5b5bd6'
_TITLE = ("<div style='font-size:1.3rem;font-weight:700;line-height:1.6;margin:0;padding:0'>{}</div>")


def section_header(title: str):
    """제목 + 밑줄. 반환값 = 제목 줄 오른쪽 칸(컨트롤·시각을 넣을 가로 컨테이너)."""
    st.markdown("<div style='height:14px'></div>", unsafe_allow_html=True)
    row = st.container(horizontal=True, vertical_alignment="bottom", gap="small")
    with row:
        st.markdown(_TITLE.format(title), unsafe_allow_html=True, width="stretch")
        right = st.container(horizontal=True, horizontal_alignment="right", vertical_alignment="center",
                             gap="small", width="content")
    st.markdown(f"<div style='border-top:3px solid {ACCENT};margin:2px 0 12px'></div>", unsafe_allow_html=True)
    return right


def section(title: str):
    """오른쪽 도구 없는 섹션."""
    section_header(title)


def refresh_button(key: str, help: str = "다시 조회") -> bool:
    """테두리 없는 새로고침 아이콘 버튼."""
    return st.button("", key=key, icon=":material/refresh:", type="tertiary", help=help)
