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


def subsection(title: str):
    """섹션 안 소제목(밑줄 없음, 섹션 제목보다 작게)."""
    st.markdown(f"<div style='font-size:1.05rem;font-weight:700;margin:10px 0 4px'>{title}</div>",
                unsafe_allow_html=True)


def tool_row(align: str = "bottom"):
    """밑줄 아래 도구 줄(가로 배치). align: 'bottom'(입력칸+버튼) / 'center'(아이콘+글자)."""
    return st.container(horizontal=True, vertical_alignment=align, gap="small")


def status_text(text: str, target=None):
    """새로고침 옆 상태 글자 — 버튼과 같은 40px 줄 높이로 가운데 정렬(캡션과 같은 14px·흐림 0.6).
    아래 16px 여백 = Streamlit 마크다운 기본 -16px 여백 상쇄(안 하면 요소 높이 24px 로 잡혀 8px 내려감, 실측)."""
    (target or st).markdown(
        f"<div style='height:40px;line-height:40px;font-size:14px;opacity:.6;white-space:nowrap;margin:0 0 16px 0'>{text}</div>",
        unsafe_allow_html=True)


def refresh_button(key: str, help: str = "다시 조회", on_click=None) -> bool:
    """테두리 없는 새로고침 아이콘 버튼."""
    return st.button("", key=key, icon=":material/refresh:", type="tertiary", help=help, on_click=on_click)


# 조회 중 표시 — 새로고침 버튼과 같은 글리프·크기·자리(배포 화면 실측: 버튼 16×40px, 아이콘
# 'Material Symbols Rounded' 16px 'refresh'). 같은 아이콘을 그대로 회전만 시킨다.
SPIN_HTML = (
    "<style>@keyframes q10uspin{to{transform:rotate(360deg)}}</style>"
    "<div style='width:16px;height:40px;margin-bottom:16px;display:flex;align-items:center;justify-content:center'>"
    "<span style=\"font-family:'Material Symbols Rounded';font-size:16px;line-height:16px;width:16px;height:16px;"
    "display:inline-block;color:rgb(47,45,43);animation:q10uspin 1s linear infinite;"
    "font-feature-settings:'liga';-webkit-font-feature-settings:'liga'\">refresh</span></div>")
