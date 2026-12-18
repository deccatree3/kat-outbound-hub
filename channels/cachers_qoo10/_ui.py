"""통합 채널 섹션 제목 — 모든 섹션이 같은 높이·간격: 제목 + 전체 폭 색 밑줄.
섹션의 도구(시각·새로고침·기간·필터)는 밑줄 아래 줄에 둔다(세부 주문내역 필터와 같은 방식)."""
import streamlit as st

ACCENT = '#5b5bd6'


def section(title: str):
    st.markdown(
        f"<div style='height:14px'></div>"
        f"<div style='font-size:1.3rem;font-weight:700;line-height:1.6;margin:0'>{title}</div>"
        f"<div style='border-top:3px solid {ACCENT};margin:4px 0 12px'></div>",
        unsafe_allow_html=True)


def tool_row():
    """밑줄 아래 도구 줄(가로 배치, 아래 정렬)."""
    return st.container(horizontal=True, vertical_alignment="bottom", gap="small")


def refresh_button(key: str, help: str = "다시 조회") -> bool:
    """테두리 없는 새로고침 아이콘 버튼."""
    return st.button("", key=key, icon=":material/refresh:", type="tertiary", help=help)
