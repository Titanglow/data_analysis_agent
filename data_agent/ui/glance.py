# data_agent/ui/glance.py
"""
화면 맨 위 '한눈에 보기' · '결과 읽는 법' · 샘플 소개 카드. (2026-12-11 동료 피드백 반영)

피드백: 정보·전문 용어가 많고 같은 내용이 여러 곳에 반복돼 무엇이 중요한지 바로 알기 어렵다.
        샘플 데이터는 무엇을 확인하는 데이터인지 설명이 없다.
-> 요약 > 주요 문제 > 개선할 부분 순서로 맨 위에 한 번만 보여 주고, 세부 내용은 아래에서 접어서 본다.
"""
from __future__ import annotations

from html import escape
from pathlib import Path

import streamlit as st

# 용어 도움말 (help= 툴팁에 같이 씀)
TERM_HELP = {
    "미기입": "칸이 비어 있는 것(빈칸)입니다. 적어야 하는데 안 적은 칸이라 '고칠 대상'으로 셉니다.",
    "잘못 적힌 값": "'-', '#' 같은 기호만 있거나 한 글자(a, e 등)만 적힌 칸입니다. 빈칸은 아니지만 TC를 진행할 수 없어 고칠 대상으로 셉니다. (리포트·통계표에는 '오기 의심'으로 표시)",
    "N/A": "'해당 없음·불필요'라고 일부러 적은 값입니다. 문제(결함)로 세지 않고 건수만 참고로 보여 줍니다.",
    "기준값": "문제 비율(불량률, 빈칸 비율, FAIL 비율 등)이 이 % 를 넘으면 🚨 '기준 초과'로 표시합니다. 작성률·통과율처럼 높을수록 좋은 숫자에는 적용하지 않습니다.",
}

# 샘플 파일 소개 (파일 이름 -> 설명). 새 샘플을 넣으면 여기에 한 줄 추가하면 됨.
SAMPLE_GUIDE = {
    "sample_data.csv": {
        "what": "공장 라인별 생산·불량 기록 (가상 데이터)",
        "rows": "15건 · 일자, 라인, 생산량, 불량수, 불량유형, 설비가동률 등",
        "check": "어느 라인·어떤 불량유형이 기준(불량률 %)을 넘는지, 날짜별로 불량이 늘었는지",
        "questions": ["B라인", "도장얼룩", "야간"],
    },
    "sample_gallery_TestCase_example.xlsx": {
        "what": "갤러리 앱 테스트케이스(TC) 묶음 (요구사항·TC·추적표·커버리지 4개 시트)",
        "rows": "TC 44건 + 요구사항 18건 (보조 시트는 따로 보관)",
        "check": "빈칸·잘못 적힌 칸, 기대결과가 빠진 TC, 중복으로 보이는 TC, 요구사항이 TC로 다 덮였는지",
        "questions": ["High", "Inputdata 미기입", "상위 20건"],
    },
    "sample_배민 TC.xlsx": {
        "what": "배달 앱 기능 테스트케이스 (공개 예제 형식)",
        "rows": "63건 · TC ID, Title, Description, Precondition, Procedure, Expected Result",
        "check": "어느 칸이 많이 비어 있는지, 기대결과가 빠진 TC, 중복으로 보이는 TC",
        "questions": ["Description 미기입", "Expected Result 미기입", "상위 30건"],
    },
    "sample_위키백과_TC_샘플형식.xlsx": {
        "what": "위키백과 검색·편집 기능 테스트케이스 (짧은 예제)",
        "rows": "20건 · TC ID, Title, Description, Precondition, Procedure, Expected Result",
        "check": "TC 작성 상태(빈칸·잘못 적힌 값)와 기능별 묶음 분포",
        "questions": ["Procedure 미기입", "Expected Result 미기입", "상위 10건"],
    },
    "sample_gallery_SRS_example 1.docx": {
        "what": "갤러리 앱 요구사항 명세서(SRS) 워드 문서",
        "rows": "문서 안의 표·문장을 행으로 읽어 들입니다",
        "check": "요구사항 목록과 빠진 항목. 샘플 모드에서는 '사내 규정 참고' 문서로도 자동으로 들어갑니다",
        "questions": ["상위 10건"],
    },
    "sample_도서대출_SRS_v1.0.docx": {
        "what": "도서 대출 시스템 요구사항 명세서(SRS) 워드 문서 (가상)",
        "rows": "문서 안의 표·문장을 행으로 읽어 들입니다",
        "check": "요구사항 목록과 빠진 항목. 샘플 모드에서는 '사내 규정 참고' 문서로도 자동으로 들어갑니다",
        "questions": ["상위 10건"],
    },
}


def _term_help_for(text: str) -> str | None:
    """요약 줄에 어려운 말이 있으면 물음표(?) 도움말을 붙인다"""
    if "미기입" in text or "빈칸" in text:
        return TERM_HELP["미기입"]
    if "잘못 적힌" in text or "오기" in text:
        return TERM_HELP["잘못 적힌 값"]
    if "N/A" in text:
        return TERM_HELP["N/A"]
    if "기준" in text or "불량률" in text:
        return TERM_HELP["기준값"]
    return None


def render_sample_card(file_name: str) -> None:
    """샘플을 고르면 무엇을 확인하는 데이터인지 바로 보여 주는 카드"""
    info = SAMPLE_GUIDE.get(Path(file_name).name)
    if not info:
        st.caption(f"`{file_name}`: 설명이 등록되지 않은 샘플입니다. 셋업 후 위쪽 '한눈에 보기'에서 내용을 확인하세요.")
        return
    with st.container(border=True):
        st.markdown(f"**📄 {info['what']}**")
        st.markdown(
            f"- **데이터 양**: {info['rows']}\n"
            f"- **이걸로 확인할 수 있는 것**: {info['check']}\n"
            f"- **이렇게 물어보세요** (아래 1번 조회 칸에 입력): " + " · ".join(f"`{q}`" for q in info["questions"])
        )


def render_reading_guide(expanded: bool) -> None:
    """결과 읽는 법 3줄 + 표시 기호 설명. 샘플 모드에서는 펼치고, 실제 데이터에서는 접어 둔다."""
    with st.expander("🧭 결과 읽는 법 (처음이면 여기부터 보세요)", expanded=expanded):
        st.markdown(
            "1. **위 '한눈에 보기'** 만 보면 됩니다: 요약 → 주요 문제 → 개선할 부분 순서입니다.\n"
            "2. 숫자 근거가 궁금하면 **2번 '차트와 통계표'** 의 스위치를 켜 보세요.\n"
            "3. AI가 쓴 자세한 설명은 **3번 'AI 리포트 전문'** 을 펼쳐 보거나 엑셀·워드로 받으세요. 엑셀·워드 첫 장에도 같은 요약이 있습니다."
        )
        st.markdown(
            "**표시 기호**: 🚨 기준 초과 (먼저 고칠 것) · 🎯 비중이 큰 항목 (문제는 아니고 많이 몰린 곳) · ✅ 이상 없음"
        )
        st.markdown(
            "**자주 나오는 말**: "
            f"**미기입** = {TERM_HELP['미기입']} / "
            f"**잘못 적힌 값(오기 의심)** = '-'·기호만 또는 한 글자만 적힌 칸 / "
            f"**N/A** = 일부러 '해당 없음'이라 적은 값(문제 아님) / "
            "**기준값** = 왼쪽 메뉴에서 정한 허용 % (넘으면 🚨)"
        )


def render_glance(g: dict, meta: str = "", is_dark: bool = False) -> None:
    """한눈에 보기: ① 분석 결과 요약 ② 주요 문제 ③ 개선할 부분"""
    warn = g.get("status") == "warn"
    if is_dark:
        bg, border, fg = ("#3b0d0d", "#f87171", "#fecaca") if warn else ("#052e1c", "#34d399", "#bbf7d0")
    else:
        bg, border, fg = ("#fef2f2", "#dc2626", "#7f1d1d") if warn else ("#ecfdf5", "#059669", "#064e3b")
    icon = "🚨" if warn else "✅"
    st.markdown("#### 📌 한눈에 보기")
    st.markdown(
        f'<div style="background:{bg}; border-left:6px solid {border}; border-radius:8px; '
        f'padding:12px 16px; margin-bottom:10px; color:{fg}; font-size:1.08rem; font-weight:700;">'
        f'{icon} {escape(g.get("headline", ""))}</div>',
        unsafe_allow_html=True,
    )

    # 이전: st.columns + 테두리 상자 3개 -> 내용 줄 수에 따라 상자 높이가 제각각이었음
    # 수정: 한 줄짜리 HTML 상자 3개(flex, 같은 높이). 어려운 말 도움말은 마우스를 올리면(ⓘ) 보이게 함
    border_c = "#475569" if is_dark else "#e2e8f0"
    box_bg = "#0f172a" if is_dark else "#ffffff"
    text_c = "#e2e8f0" if is_dark else "#1f2937"
    sub_c = "#94a3b8" if is_dark else "#6b7280"

    def _item(text: str, bold_value: str | None = None) -> str:
        tip = _term_help_for(text)
        tip_html = (f' <span title="{escape(tip)}" style="cursor:help; color:{sub_c}; font-size:0.8em;">ⓘ</span>'
                    if tip else "")
        body = escape(text) + (f": <b>{escape(bold_value)}</b>" if bold_value is not None else "")
        return f'<li style="margin:4px 0;">{body}{tip_html}</li>'

    m_items = "".join(_item(k, v) for k, v in g.get("metrics", [])) or "<li>없음</li>"
    p_items = "".join(_item(p) for p in (g.get("problems") or ["없음"]))
    a_items = "".join(_item(a) for a in (g.get("actions") or ["없음"]))
    a_note = ("AI 리포트 4번 '즉시 조치'에서 가져왔습니다." if g.get("actions_by_ai")
              else "숫자로 자동 정리한 제안입니다. AI 분석을 돌리면 AI 제안으로 바뀝니다.")

    def _box(title: str, inner: str, note: str = "") -> str:
        note_html = f'<div style="margin-top:auto; padding-top:8px; font-size:0.8rem; color:{sub_c};">{escape(note)}</div>' if note else ""
        return (f'<div style="flex:1 1 0; min-width:240px; display:flex; flex-direction:column; background:{box_bg}; '
                f'border:1px solid {border_c}; border-radius:10px; padding:12px 16px; color:{text_c}; font-size:0.95rem;">'
                f'<div style="font-weight:700; margin-bottom:6px;">{title}</div>{inner}{note_html}</div>')

    st.markdown(
        '<div style="display:flex; gap:14px; align-items:stretch; flex-wrap:wrap; margin-bottom:6px;">'
        + _box("① 분석 결과 요약", f'<ul style="margin:0; padding-left:1.2em;">{m_items}</ul>')
        + _box("② 주요 문제", f'<ol style="margin:0; padding-left:1.4em;">{p_items}</ol>')
        + _box("③ 개선할 부분", f'<ol style="margin:0; padding-left:1.4em;">{a_items}</ol>', a_note)
        + "</div>",
        unsafe_allow_html=True,
    )
    if meta:
        st.caption(meta)


# ---------------- 튜토리얼 (처음 사용 안내) ----------------
# 게임 튜토리얼처럼 처음 들어오면 한 번 자동으로 뜨고, 이후에는 맨 위 '🎓 사용법' 버튼으로 다시 볼 수 있음
TUTORIAL_AUTO_OPEN = True  # 처음 접속 때 자동으로 띄울지 (False면 버튼으로만)

_TUTORIAL_STEPS = [
    ("👋 환영합니다", [
        "이 앱은 **엑셀·CSV·워드 파일을 올리면 숫자를 세고, AI가 문제점과 개선 방법을 정리**해 줍니다.",
        "5단계만 보면 바로 쓸 수 있어요. 언제든 맨 위 **🎓 사용법** 버튼으로 다시 볼 수 있습니다.",
    ]),
    ("1단계 · 파일 올리기", [
        "맨 위 **Upload** 에 분석할 파일을 올리세요. (엑셀 .xlsx · CSV · 워드 .docx)",
        "파일이 없으면 **💡 샘플 데이터로 먼저 체험해 보기** 를 펼쳐 샘플을 고르고 **🚀 셋업** 을 누르세요.",
        "샘플을 고르면 어떤 데이터인지, 무엇을 물어보면 되는지 카드로 알려 줍니다.",
    ]),
    ("2단계 · 한눈에 보기", [
        "파일을 올리면 바로 **📌 한눈에 보기** 가 나옵니다.",
        "**① 요약 → ② 주요 문제 → ③ 개선할 부분** 순서로 읽으면 끝입니다.",
        "🚨 는 기준을 넘은 것(먼저 고칠 것), ✅ 는 이상 없음입니다.",
    ]),
    ("3단계 · 원하는 데이터만 고르기 (선택)", [
        "**1️⃣ 데이터 조회** 칸에 말로 적으면 그 데이터만 골라 줍니다.",
        "예) 생산 데이터: `B라인`, `도장얼룩` / TC 데이터: `Description 미기입`, `상위 30건`",
        "비워 두면 전체 데이터를 분석합니다. 칸 아래에 **이 데이터에 맞는 예시** 가 나옵니다.",
    ]),
    ("4단계 · AI 분석 시작", [
        "**3️⃣ AI 분석 리포트 만들기** 의 **🚀 AI 분석 시작** 버튼을 누르세요. 질문은 자동으로 들어가 있습니다.",
        "끝나면 맨 위 **한눈에 보기** 의 ③ 개선할 부분이 AI 제안으로 바뀝니다.",
        "**엑셀·워드 다운로드** 버튼으로 보고서를 받을 수 있고, 첫 장에 같은 요약이 들어 있습니다.",
    ]),
    ("5단계 · 필요할 때만 펼쳐 보기", [
        "**왼쪽 메뉴 · 기준값(%)**: 이 값을 넘으면 🚨 로 표시됩니다. 바꾸면 요약이 바로 다시 계산됩니다.",
        "**2️⃣ 차트와 통계표**: 숫자 근거가 궁금할 때 스위치를 켜서 봅니다.",
        "**4️⃣ 추가 기능**: AI에게 더 묻거나(채팅), 답이 매번 같은지 확인할 때 씁니다.",
        "**왼쪽 메뉴 · 과거 분석 기록**: 예전에 분석한 결과를 다시 불러옵니다.",
    ]),
]


@st.dialog("🎓 사용법 안내", width="large")
def _tutorial_dialog() -> None:
    step = int(st.session_state.get("tutorial_step", 0))
    step = max(0, min(step, len(_TUTORIAL_STEPS) - 1))
    title, lines = _TUTORIAL_STEPS[step]
    st.progress((step + 1) / len(_TUTORIAL_STEPS), text=f"{step + 1} / {len(_TUTORIAL_STEPS)}")
    st.markdown(f"### {title}")
    for line in lines:
        st.markdown(f"- {line}")
    c1, c2, c3 = st.columns(3)
    if c1.button("◀ 이전", disabled=step == 0, width="stretch", key="tut_prev"):
        st.session_state["tutorial_step"] = step - 1
        st.rerun(scope="fragment")
    if step < len(_TUTORIAL_STEPS) - 1:
        if c2.button("다음 ▶", type="primary", width="stretch", key="tut_next"):
            st.session_state["tutorial_step"] = step + 1
            st.rerun(scope="fragment")
        if c3.button("건너뛰기", width="stretch", key="tut_skip"):
            st.session_state["tutorial_step"] = 0
            st.rerun()
    else:
        if c2.button("✅ 시작하기", type="primary", width="stretch", key="tut_done"):
            st.session_state["tutorial_step"] = 0
            st.rerun()


def render_tutorial_entry() -> None:
    """맨 위 '🎓 사용법' 버튼 + 처음 접속 때 한 번 자동으로 열기"""
    first_visit = TUTORIAL_AUTO_OPEN and not st.session_state.get("tutorial_seen", False)
    st.session_state["tutorial_seen"] = True
    if st.button("🎓 사용법 (처음이면 눌러 보세요)", key="open_tutorial_btn") or first_visit:
        st.session_state["tutorial_step"] = 0 if not first_visit else st.session_state.get("tutorial_step", 0)
        _tutorial_dialog()
