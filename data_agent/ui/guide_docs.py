# data_agent/ui/guide_docs.py
"""
사이드바 '📘 사용법 및 문서' 메뉴 (2026-12-30)

맨 위 튜토리얼 창은 처음 한 번 보고 나면 다시 찾기 어려워서,
사이드바에서 언제든 기능 안내서를 앱 안에서 보거나 PDF로 받을 수 있게 함.
문서 파일: docs/guide/user_guide.pdf, 화면용 쪽 이미지: docs/guide/page-*.png
(안내서를 고치면 같은 폴더의 PDF와 쪽 이미지를 같이 바꿔 넣으면 됨)
"""
from __future__ import annotations

from pathlib import Path

import streamlit as st

GUIDE_DIR = Path(__file__).resolve().parents[2] / "docs" / "guide"
GUIDE_PDF = GUIDE_DIR / "user_guide.pdf"
PDF_DOWNLOAD_NAME = "데이터분석_AI에이전트_사용가이드.pdf"


def _page_images() -> list[Path]:
    return sorted(GUIDE_DIR.glob("page-*.png"), key=lambda p: int(p.stem.split("-")[-1]))


@st.dialog("📘 사용 가이드 (기능 안내서)", width="large")
def _guide_dialog() -> None:
    """PPT처럼 한 쪽씩 넘겨 보기 (12/30 피드백: 전체를 한 번에 펼치니 너무 길다)"""
    pages = _page_images()
    if not pages:
        st.info("가이드 이미지가 없습니다. 아래 PDF 받기를 이용하세요.")
    else:
        n = len(pages)
        idx = min(max(int(st.session_state.get("guide_page", 0)), 0), n - 1)
        c1, c2, c3 = st.columns([1, 2, 1])
        if c1.button("◀ 이전", key="guide_prev", disabled=idx == 0, width="stretch"):
            idx -= 1
        if c3.button("다음 ▶", key="guide_next", disabled=idx >= n - 1, width="stretch"):
            idx += 1
        st.session_state["guide_page"] = idx
        c2.markdown(f"<div style='text-align:center;padding-top:6px'><b>{idx + 1} / {n} 쪽</b></div>", unsafe_allow_html=True)
        st.image(str(pages[idx]), width=700)  # A4 세로 한 쪽이 화면에 거의 다 들어오는 크기
    if GUIDE_PDF.exists():
        st.download_button(
            "⬇️ PDF로 받기", data=GUIDE_PDF.read_bytes(), file_name=PDF_DOWNLOAD_NAME,
            mime="application/pdf", key="guide_pdf_dialog", width="stretch",
        )


def render_sidebar_guide() -> None:
    """사이드바에 넣는 사용법·문서 메뉴"""
    with st.expander("📘 사용법 및 문서", expanded=False):
        st.markdown(
            "1. 파일을 올리거나 샘플을 고릅니다.\n"
            "2. **🔍 AI 원인 집중 분석 실행** 버튼을 누릅니다.\n"
            "3. 맨 위 **한눈에 보기**부터 읽고, 궁금한 건 4번에서 물어봅니다."
        )
        if not GUIDE_DIR.exists():
            st.caption("가이드 문서가 아직 없습니다 (docs/guide).")
            return
        if st.button("📖 사용 가이드 보기", key="open_guide_btn", width="stretch"):
            st.session_state["guide_page"] = 0
            _guide_dialog()
        if GUIDE_PDF.exists():
            st.download_button(
                "⬇️ 사용 가이드 PDF 받기", data=GUIDE_PDF.read_bytes(), file_name=PDF_DOWNLOAD_NAME,
                mime="application/pdf", key="guide_pdf_sidebar", width="stretch",
            )
