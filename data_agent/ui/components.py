import streamlit as st
import pandas as pd
from pathlib import Path
from data_agent.excel_exporter import shorten_long_label, table_to_prompt_text

def _build_compact_sample_str(df: pd.DataFrame, max_rows: int = 5) -> str:
    if df is None or len(df) == 0:
        return "데이터 없음"
    important_cols = [c for c in df.columns if any(k in str(c).lower() for k in ["id", "title", "procedure", "result", "status", "priority", "domain", "라인", "생산", "불량"])]
    if not important_cols:
        important_cols = list(df.columns[:10])
    sub = df[important_cols].head(max_rows).copy()
    for c in sub.columns:
        sub[c] = sub[c].apply(lambda x: shorten_long_label(str(x).replace("\n", " "), 20))
    return table_to_prompt_text(sub)



def get_file_type_badge(filename: str) -> tuple[str, str]:
    ext = Path(filename).suffix.lower()
    if ext == ".xlsx":
        return "📊 엑셀 (.xlsx)", f"📊 [Excel] {filename}"
    if ext == ".csv":
        return "📈 CSV (.csv)", f"📈 [CSV] {filename}"
    if ext == ".docx":
        return "📄 워드 (.docx)", f"📄 [Word] {filename}"
    if ext == ".txt":
        return "📝 텍스트 (.txt)", f"📝 [TXT] {filename}"
    if ext == ".hwp":
        return "📝 한글 (.hwp)", f"📝 [HWP] {filename}"
    return "📁 기타 파일", f"📁 {filename}"



def build_pipeline_status_html(
        has_file: bool,
        has_query_df: bool,
        saved_results: dict,
        running_stage: int = 0,
        running_msg: str = "",
) -> str:
    has_analysis = bool(saved_results) and running_stage == 0
    has_verified_report = has_analysis and any(bool(v.get("report")) for v in saved_results.values())
    has_excel_pkg = has_analysis and any(bool(v.get("excel_bytes")) for v in saved_results.values())

    steps_cfg = [
        (1, "1. 문서·시트·양식 스캔", "done" if has_file else "wait", "다중 파일·시트 검증 완료" if has_file else "파일 업로드 대기"),
        (2, "2. SQLite DB·정밀 집계", "done" if has_query_df else "wait", "조회 데이터 집계 완료" if has_query_df else "데이터 집계 대기"),
        (
            3,
            "3. 3대 AI 병렬 추론",
            "running" if running_stage == 3 else ("done" if (has_analysis or running_stage > 3) else "wait"),
            running_msg if running_stage == 3 else (f"{len(saved_results)}개 모델 추론 완료" if has_analysis else "분석 실행 대기"),
        ),
        (
            4,
            "4. 리포트 품질 검증·보정",
            "running" if running_stage == 4 else ("done" if has_verified_report else "wait"),
            "수치·기준값 실시간 검증 중..." if running_stage == 4 else ("수치·기준값 정제 완료" if has_verified_report else "리포트 검증 대기"),
        ),
        (
            5,
            "5. 엑셀·워드 패키징 완료",
            "running" if running_stage == 4 else ("done" if has_excel_pkg else "wait"),
            "엑셀·워드 문서 생성 중..." if running_stage == 4 else ("엑셀(.xlsx)·워드(.docx) 완료" if has_excel_pkg else "문서 생성 대기"),
        ),
    ]

    cards_html = []
    is_dark = st.session_state["ui_dark_mode"]

    for num, title, state_code, desc in steps_cfg:
        if state_code == "done":
            bg, border, title_col, sub_col, icon = ("#064e3b", "#059669", "#34d399", "#a7f3d0", "✅") if is_dark else ("#ecfdf5", "#10b981", "#065f46", "#047857", "✅")
        elif state_code == "running":
            bg, border, title_col, sub_col, icon = ("#1e3a8a", "#2563eb", "#60a5fa", "#bfdbfe", "🔄") if is_dark else ("#eff6ff", "#2563eb", "#1e40af", "#1d4ed8", "🔄")
        else:
            bg, border, title_col, sub_col, icon = ("#1e293b", "#475569", "#94a3b8", "#cbd5e1", "⏳") if is_dark else ("#f8fafc", "#cbd5e1", "#64748b", "#94a3b8", "⏳")

        cards_html.append(
            f'<div style="flex:1; min-width:155px; background:{bg}; border:2px solid {border}; '
            f'border-radius:10px; padding:10px 12px; text-align:center; box-shadow:0 1px 3px rgba(0,0,0,0.05);">'
            f'<div style="font-size:0.86rem; font-weight:700; color:{title_col};">{icon} {title}</div>'
            f'<div style="font-size:0.74rem; color:{sub_col}; margin-top:4px; font-weight:600;">{desc}</div>'
            f'</div>'
        )

    header_col = "#f8fafc" if is_dark else "#1e293b"
    return (
        '<div style="margin: 4px 0 14px 0;">'
        f'<div style="font-size:0.92rem; font-weight:700; color:{header_col}; margin-bottom:8px;">'
        '⚡ 실시간 파이프라인 가동현황</div>'
        f'<div style="display:flex; gap:10px; flex-wrap:wrap;">{"".join(cards_html)}</div>'
        '</div>'
    )



def style_dataframe_with_colors(df: pd.DataFrame):
    def _highlight_cell(val):
        s = str(val)
        if "빨강" in s or "🔴" in s or "FAIL" in s.upper() or "확인 필요" in s:
            return "background-color: #FEE2E2; color: #991B1B; font-weight: bold;"
        if "초록" in s or "🟢" in s or ("기준(" in s and "이상 비중" in s):
            return "background-color: #DCFCE7; color: #166534; font-weight: bold;"
        if "노랑" in s or "주황" in s or "🟡" in s or "🟠" in s:
            return "background-color: #FEF9C3; color: #854D0E; font-weight: bold;"
        if "🎨" in s or "🔵" in s:
            return "background-color: #DBEAFE; color: #1E40AF; font-weight: bold;"
        return ""

    # 숫자와 글자가 섞인 컬럼(예: 보조 시트 'Unnamed: 1')은 Arrow 변환 경고(ArrowTypeError)가 나므로 글자로 통일
    obj_cols = [c for c in df.columns if df[c].dtype == object]
    if obj_cols:
        df = df.copy()
        for c in obj_cols:
            df[c] = df[c].map(lambda v: "" if v is None or (isinstance(v, float) and v != v) else str(v))
    if len(df) <= 300:
        return df.style.map(_highlight_cell)
    return df



