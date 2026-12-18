"""통합 채널 섹션 제목 — 크게 + 전체 폭 색 밑줄로 섹션 구분."""
import streamlit as st

ACCENT = '#5b5bd6'


def section_title(target, title: str):
    """제목 글자만 (컬럼 안에 넣을 때). 이어서 section_rule() 로 전체 폭 밑줄."""
    target.markdown(f"<div style='font-size:1.3rem;font-weight:700;margin-top:18px;line-height:2.2'>{title}</div>",
                    unsafe_allow_html=True)


def section_rule():
    st.markdown(f"<div style='border-top:3px solid {ACCENT};margin:0 0 14px'></div>", unsafe_allow_html=True)


def section(title: str):
    """제목 + 밑줄 (오른쪽 컨트롤 없는 섹션)."""
    section_title(st, title)
    section_rule()
