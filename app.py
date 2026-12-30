import io
import os
import re
import json
import hmac
import hashlib
import sqlite3
import time
import uuid
from contextlib import closing
from html import escape
from pathlib import Path
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

import streamlit as st
import pandas as pd
import plotly.express as px

# ----------------- 분리된 커스텀 UI 및 로직 모듈 임포트 -----------------
from data_agent.ui.components import (
    _build_compact_sample_str,
    get_file_type_badge,
    build_pipeline_status_html,
    style_dataframe_with_colors
)
from data_agent.ui.chatflow import (
    _detect_mentioned_columns,
    build_smart_sql,
    generate_smart_assistant_question,
    fetch_related_news_links,
    render_related_links_box,
    _filter_within_target_df,
    _execute_chat_turn,
    render_chat_messenger_ui,
    render_floating_popup_chat_window,
    export_consistency_benchmark_to_docx,
    show_model_visual_popup,
    load_history_bookmarks,
    save_to_history_bookmark,
    batch_delete_history_bookmarks,
    HISTORY_FILE_PATH_REAL,
    HISTORY_FILE_PATH_SAMPLE,
    render_visualization_fragment,
    render_agent_analysis_section,
    render_advanced_extensions_hub,
    _stat_tables_cached,
)
from data_agent.ui.glance import render_glance, render_reading_guide, render_sample_card, render_tutorial_entry, TERM_HELP
from data_agent.ui.guide_docs import render_sidebar_guide
from data_agent.summary import build_glance, suggest_queries

from data_agent.config import (
    PRIMARY_COLOR,
    DISTINCT_PALETTE,
    DEFAULT_DEFECT_THRESHOLD,
    MODEL_LABELS,
)
from data_agent.graph import build_agent_graph
from data_agent.excel_exporter import (
    export_analysis_to_excel,
    export_combined_analysis_to_excel,
    export_analysis_to_docx,
    export_combined_analysis_to_docx,
    build_korean_stat_tables,
    evaluate_threshold_verdict,
    parse_report_into_sections,
    shorten_long_label,
)
from data_agent.llm import get_installed_ollama_models, call_llm
from data_agent.tools.data_loader import (
    load_and_sync_to_db,
    filter_by_keywords,
    run_sql_query,
    export_db_to_sql_script,
    extract_knowledge_text,
    TABLE_NAME,
)
from data_agent.tools.visualizer import (
    is_manufacturing_df,
    render_validation_banner,
    render_smart_charts,
)

CONFIG_DIR = Path(".streamlit")
CONFIG_FILE = CONFIG_DIR / "config.toml"


def _apply_theme_to_toml(is_dark: bool):
    CONFIG_DIR.mkdir(exist_ok=True)
    theme_base = "dark" if is_dark else "light"
    CONFIG_FILE.write_text(f'[theme]\nbase = "{theme_base}"\nprimaryColor = "{PRIMARY_COLOR}"\n', encoding="utf-8")


if not CONFIG_FILE.exists():
    _apply_theme_to_toml(is_dark=False)

st.set_page_config(page_title="사내 데이터 분석 Agent", layout="wide")

if "saved_results" not in st.session_state:
    st.session_state["saved_results"] = {}
if "last_analyzed_df" not in st.session_state:
    st.session_state["last_analyzed_df"] = None
if "last_summary_df" not in st.session_state:
    st.session_state["last_summary_df"] = None
if "last_aux_sheets" not in st.session_state:
    st.session_state["last_aux_sheets"] = {}
if "pipeline_logs" not in st.session_state:
    st.session_state["pipeline_logs"] = []
if "current_file_sig" not in st.session_state:
    st.session_state["current_file_sig"] = ""
if "uploader_key" not in st.session_state:
    st.session_state["uploader_key"] = 0
if "chat_history" not in st.session_state:
    st.session_state["chat_history"] = []
if "chat_popup_mode" not in st.session_state:
    st.session_state["chat_popup_mode"] = False
if "chat_popup_wide" not in st.session_state:
    st.session_state["chat_popup_wide"] = False
if "chat_popup_minimized" not in st.session_state:
    st.session_state["chat_popup_minimized"] = False
if "consistency_data" not in st.session_state:
    st.session_state["consistency_data"] = None
if "bookmark_folder_name" not in st.session_state:
    st.session_state["bookmark_folder_name"] = "기타"
if "use_sample_data" not in st.session_state:
    st.session_state["use_sample_data"] = False
if "selected_sample_data_file" not in st.session_state:
    st.session_state["selected_sample_data_file"] = None
if "history_view_mode" not in st.session_state:
    st.session_state["history_view_mode"] = False

# 임시 API 키 세션 저장용
if "temp_groq_key" not in st.session_state:
    st.session_state["temp_groq_key"] = ""
if "temp_gemini_key" not in st.session_state:
    st.session_state["temp_gemini_key"] = ""

# ---------------- 세션(사용자)별 SQLite DB ----------------
# 이전: 모듈 전역 dl_module.DB_PATH를 덮어쓰고 단일 파일/단일 테이블을 replace
#   -> 서버에서 여러 명이 동시에 쓰면 A의 업로드가 B의 조회 결과를 덮어씀.
#   -> 또 스크립트 맨 위에서 경로를 한 번만 정해, 샘플 모드에서 업로드한 첫 실행은 실무 데이터가 sample DB에 기록됨.
# 수정: 브라우저 세션마다 고유 DB 파일을 쓰고, 쓰기/조회 시점마다 현재 모드로 경로를 다시 계산.
SESSION_DB_DIR = Path(".session_db")
SESSION_DB_MAX_AGE_SEC = 24 * 3600


@st.cache_data(ttl=3600, show_spinner=False)
def _cleanup_stale_session_dbs(_hour_bucket: int) -> int:
    """24시간 이상 갱신되지 않은 세션 DB 파일 정리 (1시간에 한 번만 실행)"""
    removed = 0
    if SESSION_DB_DIR.exists():
        now = time.time()
        for f in SESSION_DB_DIR.glob("*.db"):
            try:
                if now - f.stat().st_mtime > SESSION_DB_MAX_AGE_SEC:
                    f.unlink()
                    removed += 1
            except OSError:
                pass
    return removed


def _active_db_path() -> Path:
    if "session_db_id" not in st.session_state:
        st.session_state["session_db_id"] = uuid.uuid4().hex[:12]
    kind = "sample" if st.session_state.get("use_sample_data") else "internal"
    SESSION_DB_DIR.mkdir(exist_ok=True)
    return SESSION_DB_DIR / f"{kind}_{st.session_state['session_db_id']}.db"


def _active_db_download_name() -> str:
    return "sample_analysis.db" if st.session_state.get("use_sample_data") else "internal_analysis.db"


_cleanup_stale_session_dbs(int(time.time() // 3600))


# ---------------- 파일 파싱 / DB 쓰기 캐시 ----------------
# 이전: Streamlit은 위젯을 하나만 눌러도 스크립트 전체를 다시 실행 -> 매번 엑셀 전체 재파싱 + SQLite 테이블 재기록.
# 수정: (파일명, 내용 해시, 시트) 기준으로 파싱 결과를 세션에 캐시하고, DB는 내용이 바뀔 때만 다시 씀.
_PARSE_CACHE_MAX = 6


def _file_bytes(file_obj) -> bytes:
    if hasattr(file_obj, "getvalue"):
        return file_obj.getvalue()
    pos = file_obj.tell()
    file_obj.seek(0)
    data = file_obj.read()
    file_obj.seek(pos)
    return data


def _parse_file_cached(file_obj, selected_sheet="ALL"):
    """반환: (캐시키, (df, sheet_names, sheet_counts, aux_sheets)). DB에는 쓰지 않음."""
    key = (file_obj.name, hashlib.sha1(_file_bytes(file_obj)).hexdigest(), selected_sheet)
    cache = st.session_state.setdefault("_parse_cache", {})
    if key not in cache:
        file_obj.seek(0)
        cache[key] = load_and_sync_to_db(file_obj, selected_sheet=selected_sheet, write_db=False)
        while len(cache) > _PARSE_CACHE_MAX:
            cache.pop(next(iter(cache)))
    return key, cache[key]


def _sync_df_to_active_db(df: pd.DataFrame, data_key) -> None:
    """현재 세션 DB에 df를 기록. 같은 데이터가 이미 기록돼 있으면 건너뜀."""
    path = _active_db_path()
    state_key = (str(path), data_key)
    if st.session_state.get("_db_synced_key") == state_key and path.exists():
        return
    if len(df) > 0:
        with closing(sqlite3.connect(path)) as conn:
            df.to_sql(TABLE_NAME, conn, if_exists="replace", index=False)
    st.session_state["_db_synced_key"] = state_key


@st.cache_data(ttl=60, show_spinner=False)
def _cached_ollama_models() -> list[str]:
    # Ollama가 꺼져 있으면 매 실행마다 1초씩 대기하던 조회를 60초 캐시
    return get_installed_ollama_models()

current_theme_is_dark = False
if CONFIG_FILE.exists() and 'base = "dark"' in CONFIG_FILE.read_text(encoding="utf-8"):
    current_theme_is_dark = True
if "ui_dark_mode" not in st.session_state:
    st.session_state["ui_dark_mode"] = current_theme_is_dark

popup_width_css = "min(920px, 72vw)" if st.session_state.get("chat_popup_wide") else "min(620px, 48vw)"

st.markdown(
    f"""
    <style>
    :root {{ --primary-color: #059669 !important; }}
    span[data-baseweb="tag"],
    div[data-baseweb="select"] span[data-baseweb="tag"],
    [data-testid="stMultiSelect"] span[data-baseweb="tag"] {{
        background-color: #059669 !important;
        color: #ffffff !important;
        border-radius: 6px !important;
        font-weight: 600 !important;
    }}
    span[data-baseweb="tag"] span {{ color: #ffffff !important; }}
    div[role="radiogroup"] label > div:first-child {{ border-color: #059669 !important; }}
    div[role="radiogroup"] label[data-baseweb="radio"] > div:first-child {{
        background-color: #059669 !important;
        border-color: #059669 !important;
    }}
    button[kind="primary"], [data-testid="stBaseButton-primary"] {{
        background-color: #059669 !important;
        border-color: #059669 !important;
        color: white !important;
    }}
    button[kind="primary"]:hover, [data-testid="stBaseButton-primary"]:hover {{
        background-color: #047857 !important;
        border-color: #047857 !important;
    }}
    div[data-testid="stVerticalBlock"]:has(#floating-chat-marker):not(:has(div[data-testid="stVerticalBlock"] #floating-chat-marker)) {{
        position: fixed !important;
        bottom: 22px !important;
        right: 26px !important;
        width: {popup_width_css} !important;
        max-height: 86vh !important;
        overflow-y: auto !important;
        overflow-x: hidden !important;
        background-color: {'#1e1e1e' if st.session_state["ui_dark_mode"] else '#ffffff'} !important;
        border: 2.5px solid #059669 !important;
        border-radius: 16px !important;
        box-shadow: 0 20px 50px rgba(0, 0, 0, 0.28) !important;
        z-index: 999990 !important;
        padding: 14px 18px 18px 18px !important;
    }}
    </style>
    """,
    unsafe_allow_html=True,
)


def reset_all_inputs_and_files():
    st.session_state["uploader_key"] += 1
    st.session_state["saved_results"] = {}
    st.session_state["last_analyzed_df"] = None
    st.session_state["last_summary_df"] = None
    st.session_state["last_aux_sheets"] = {}
    st.session_state["pipeline_logs"] = []
    st.session_state["current_file_sig"] = ""
    st.session_state["chat_history"] = []
    st.session_state["chat_popup_mode"] = False
    st.session_state["chat_popup_wide"] = False
    st.session_state["chat_popup_minimized"] = False
    st.session_state["consistency_data"] = None
    st.session_state["use_sample_data"] = False
    st.session_state["selected_sample_data_file"] = None
    st.session_state["bookmark_folder_name"] = "기타"
    st.session_state["history_view_mode"] = False
    st.session_state["is_analyzing"] = False
    for k in ["nl_q_input", "kw_q_input"]:
        if k in st.session_state:
            del st.session_state[k]


class FakeUploadedFile(io.BytesIO):
    def __init__(self, filepath):
        with open(filepath, "rb") as f:
            super().__init__(f.read())
        self.name = os.path.basename(filepath)
        self.size = os.path.getsize(filepath)


@st.dialog("⚙️ 관리자 전용 북마크 센터 (기록 대량 삭제)", width="large")
def show_admin_dashboard():
    # 기본값 2015 유지(서버 기록 삭제용). 바꾸고 싶으면 .env에 ADMIN_PASSWORD 지정 (빈 값이면 기본값 사용)
    admin_pw = (os.getenv("ADMIN_PASSWORD") or "").strip() or "2015"
    pwd = st.text_input("관리자 비밀번호를 입력하세요 ", type="password")
    if pwd and hmac.compare_digest(pwd.encode("utf-8"), admin_pw.encode("utf-8")):
        st.success("✅ 관리자 인증 완료")
        st.markdown("체크박스를 선택하여 여러 개의 분석 기록을 한 번에 영구 삭제할 수 있습니다.")

        hist_real = load_history_bookmarks(HISTORY_FILE_PATH_REAL)
        hist_sample = load_history_bookmarks(HISTORY_FILE_PATH_SAMPLE)

        all_hist = []
        for h in hist_real: h["_type"] = "실무 데이터"
        for h in hist_sample: h["_type"] = "샘플 데이터"
        all_hist.extend(hist_real)
        all_hist.extend(hist_sample)

        if not all_hist:
            st.info("현재 저장된 과거 분석 기록이 없습니다.")
            return

        all_hist.sort(key=lambda x: x["id"], reverse=True)

        delete_options = {h["id"]: f"[{h['_type']}] {h['folder']} ➔ {h['file_name']} (기준 {h.get('threshold', 1.5)}%) / 날짜: {h['id'][5:16]}" for h in all_hist}

        selected_ids_to_delete = st.multiselect(
            "🗑️ 삭제할 분석 기록을 모두 골라주세요:",
            options=list(delete_options.keys()),
            format_func=lambda x: delete_options[x]
        )

        del_c1, del_c2 = st.columns([1, 1])
        with del_c1:
            if st.button("🚨 선택한 기록 영구 삭제", type="primary", width="stretch"):
                if not selected_ids_to_delete:
                    st.warning("삭제할 항목을 먼저 선택해주세요.")
                else:
                    real_ids_to_delete = [h["id"] for h in hist_real if h["id"] in selected_ids_to_delete]
                    sample_ids_to_delete = [h["id"] for h in hist_sample if h["id"] in selected_ids_to_delete]
                    if real_ids_to_delete:
                        batch_delete_history_bookmarks(HISTORY_FILE_PATH_REAL, real_ids_to_delete)
                    if sample_ids_to_delete:
                        batch_delete_history_bookmarks(HISTORY_FILE_PATH_SAMPLE, sample_ids_to_delete)
                    st.session_state["history_view_mode"] = False
                    st.rerun()

        with del_c2:
            log_df = pd.DataFrame([{
                "구분": h["_type"],
                "분석 일시": h["id"],
                "폴더(북마크)": h["folder"],
                "파일명": h["file_name"],
                "기준값(%)": h.get("threshold", 1.5),
            } for h in all_hist])
            csv_bytes = log_df.to_csv(index=False, encoding='utf-8-sig').encode('utf-8-sig')
            st.download_button(
                label="📊 전체 분석 이력 내보내기 (.csv)",
                data=csv_bytes,
                file_name=f"Admin_Analysis_Logs_{datetime.now().strftime('%m%d')}.csv",
                mime="text/csv",
                width="stretch"
            )
    elif pwd:
        st.error("비밀번호가 틀렸습니다.")


st.title("📊 자연어 기반 사내 데이터 분석 Agent")
render_tutorial_entry()

up_col1, up_col2 = st.columns([4, 1])
with up_col1:
    uploaded_files = st.file_uploader(
        "📂 사내 데이터 분석용 파일 업로드 (엑셀/CSV/워드 동시 분석 지원)",
        type=["csv", "xlsx", "docx"],
        accept_multiple_files=True,
        key=f"file_uploader_{st.session_state['uploader_key']}",
    )
with up_col2:
    st.markdown("<div style='margin-top:28px;'></div>", unsafe_allow_html=True)
    if st.button("🔄 업로드 파일·입력 전체 초기화", key="top_reset_all_btn", width="stretch"):
        reset_all_inputs_and_files()
        st.rerun()

with st.expander("💡 샘플 데이터로 먼저 체험해 보기 (파일 없이 바로 시작)", expanded=False):
    st.markdown("`sample_file` 폴더의 예제 파일을 불러옵니다. 파일을 고르면 어떤 데이터인지 아래에 설명이 나옵니다.")

    sample_dir = Path("sample_file")
    sample_files_in_dir = []
    if sample_dir.exists() and sample_dir.is_dir():
        sample_files_in_dir = [
            f.name for f in sample_dir.iterdir()
            if f.name.startswith("sample_") and f.name.endswith(('.xlsx', '.csv', '.docx'))
        ]

    if not sample_files_in_dir:
        st.warning("⚠️ `sample_file` 폴더 안에 `sample_`로 시작하는 엑셀/워드 파일이 없습니다.")
    else:
        sample_btn_c1, sample_btn_c2 = st.columns([2, 1])
        with sample_btn_c1:
            selected_sample = st.selectbox(
                "테스트할 메인 데이터(샘플 파일)를 선택하세요:",
                options=sample_files_in_dir,
                key="sample_file_selector"
            )
        with sample_btn_c2:
            st.markdown("<div style='margin-top:28px;'></div>", unsafe_allow_html=True)
            if st.button("🚀 선택한 샘플 파일 셋업", type="primary", width="stretch"):
                st.session_state["use_sample_data"] = True
                st.session_state["history_view_mode"] = False
                st.session_state["selected_sample_data_file"] = str(sample_dir / selected_sample)
                st.rerun()

        # 피드백 반영: 샘플을 고르면 무슨 데이터인지·무엇을 확인할 수 있는지·추천 질문을 바로 보여 줌
        render_sample_card(selected_sample)

        if st.session_state.get("use_sample_data") and st.session_state.get("selected_sample_data_file"):
            st.success(f"✅ `{Path(st.session_state['selected_sample_data_file']).name}` 데이터가 성공적으로 로드되었습니다! (하단 분석 버튼을 눌러 테스트해보세요)")

raw_df = pd.DataFrame()
aux_sheets = {}
sheet_names = []
sheet_counts = {}
active_file_name = ""

if st.session_state.get("use_sample_data") and st.session_state.get("selected_sample_data_file") and not st.session_state.get("history_view_mode"):
    sample_path = st.session_state["selected_sample_data_file"]
    fake_file = FakeUploadedFile(sample_path)

    if sample_path.endswith(('.xlsx', '.csv', '.docx')):
        _sample_key, (raw_df_all, sheet_names, sheet_counts, aux_sheets) = _parse_file_cached(fake_file, selected_sheet="ALL")
        _sync_df_to_active_db(raw_df_all, _sample_key)
        raw_df = raw_df_all
        active_file_name = Path(sample_path).name
        uploaded_files = []
    else:
        st.session_state["use_sample_data"] = False
        st.warning("지원하지 않는 포맷입니다. (Excel, CSV, DOCX만 메인 데이터로 지원)")

if uploaded_files:
    st.session_state['use_sample_data'] = False
    st.session_state["history_view_mode"] = False
    grouped_files: dict[str, list] = {}
    file_badge_map: dict[str, str] = {}
    for f_obj in uploaded_files:
        cat_label, badge_name = get_file_type_badge(f_obj.name)
        grouped_files.setdefault(cat_label, []).append(f_obj)
        file_badge_map[f_obj.name] = badge_name

    if len(uploaded_files) == 1:
        target_upload = uploaded_files[0]
        active_file_name = target_upload.name
        st.caption(f"✅ 선택된 파일: **{file_badge_map[target_upload.name]}**")
    else:
        group_summary_parts = [
            f"**{cat_name}** `{len(f_list)}개` ({', '.join(f.name for f in f_list)})"
            for cat_name, f_list in grouped_files.items()
        ]
        st.info("🗂️ **업로드 파일 확장자(유형)별 자동 분류 현황:**\n- " + "\n- ".join(group_summary_parts))

        sel_c1, sel_c2 = st.columns([1.3, 2.7])
        with sel_c1:
            cat_filter_options = ["전체 유형 보기"] + list(grouped_files.keys())
            chosen_cat_filter = st.selectbox(
                "📂 1단계: 파일 분류(확장자) 필터",
                options=cat_filter_options,
                index=0,
            )
            filtered_upload_list = (
                uploaded_files
                if chosen_cat_filter == "전체 유형 보기"
                else grouped_files.get(chosen_cat_filter, uploaded_files)
            )
            analysis_scope_mode = st.radio(
                "🔍 2단계: 분석 방식 선택",
                options=[
                    "📄 개별 파일 1개 선택 분석",
                    "📚 동시(2개 이상) 파일 선택 통합 분석",
                ],
                index=0,
            )

        with sel_c2:
            filtered_names = [f.name for f in filtered_upload_list]
            if analysis_scope_mode.startswith("📄"):
                chosen_single_name = st.radio(
                    "분석할 파일을 선택하세요 (확장자 배지 표시):",
                    options=filtered_names,
                    format_func=lambda x: file_badge_map.get(x, x),
                    horizontal=True,
                )
                target_upload = next(f for f in uploaded_files if f.name == chosen_single_name)
                active_file_name = target_upload.name
            else:
                chosen_multi_names = st.multiselect(
                    "동시에 통합 분석할 파일들을 선택하세요 (2개 이상 선택 가능):",
                    options=filtered_names,
                    default=filtered_names,
                    format_func=lambda x: file_badge_map.get(x, x),
                )
                target_upload = None
                if not chosen_multi_names:
                    st.warning("최소 1개 이상의 파일을 선택해 주세요.")
                else:
                    merged_dfs = []
                    merged_aux = {}
                    merged_keys = []
                    base_cols = None
                    schema_mismatch = False
                    for fname in chosen_multi_names:
                        f_obj = next(f for f in uploaded_files if f.name == fname)
                        f_key, (f_df, _, _, f_aux) = _parse_file_cached(f_obj, selected_sheet="ALL")
                        merged_keys.append(f_key)
                        if len(f_df) > 0:
                            cur_cols = set(f_df.columns) - {"시트명", "파일명"}
                            if base_cols is None:
                                base_cols = cur_cols
                            elif base_cols != cur_cols:
                                schema_mismatch = True
                            f_copy = f_df.copy()
                            # load_and_sync_to_db()가 이미 '파일명' 컬럼을 넣어 주므로 insert 하면 ValueError 발생 -> 값만 덮어쓰기
                            if "파일명" in f_copy.columns:
                                f_copy["파일명"] = file_badge_map.get(fname, fname)
                            else:
                                f_copy.insert(0, "파일명", file_badge_map.get(fname, fname))
                            merged_dfs.append(f_copy)
                        for k, v in f_aux.items():
                            merged_aux[f"{fname}_{k}"] = v
                    if schema_mismatch and len(chosen_multi_names) > 1:
                        st.caption("💡 서로 다른 컬럼 구조의 파일들이 함께 선택되어 '파일명' 기준으로 통합 병합되었습니다.")
                    raw_df = pd.concat(merged_dfs, ignore_index=True) if merged_dfs else pd.DataFrame()
                    _sync_df_to_active_db(raw_df, ("MULTI", tuple(merged_keys)))
                    aux_sheets = merged_aux
                    active_file_name = "MULTI_" + "_".join(chosen_multi_names)

    if target_upload is not None:
        _all_key, (raw_df_all, sheet_names, sheet_counts, aux_sheets) = _parse_file_cached(target_upload, selected_sheet="ALL")
        chosen_sheet = "ALL"

        if len(sheet_names) > 1:
            sheet_summary = " | ".join(f"**{s}**: {cnt}건" for s, cnt in sheet_counts.items())
            st.info(f"📑 **[{file_badge_map.get(target_upload.name, target_upload.name)}] 다중 시트/표 감지 (총 {len(sheet_names)}개 시트, 메인 {len(raw_df_all):,}건):** {sheet_summary}")
            sheet_options = ["ALL"] + sheet_names
            chosen_sheet = st.radio(
                "조회할 시트 범위 선택:",
                options=sheet_options,
                index=0,
                format_func=lambda x: f"📚 메인 시트 통합 조회 (총 {len(raw_df_all):,}건)" if x == "ALL" else f"📄 {x} ({sheet_counts.get(x, 0):,}건)",
                horizontal=True,
            )
            if chosen_sheet == "ALL":
                raw_df = raw_df_all
                _sync_df_to_active_db(raw_df, _all_key)
            else:
                _sheet_key, (raw_df, _, _, _) = _parse_file_cached(target_upload, selected_sheet=chosen_sheet)
                _sync_df_to_active_db(raw_df, _sheet_key)
        else:
            raw_df = raw_df_all
            _sync_df_to_active_db(raw_df, _all_key)
        active_file_name = f"{target_upload.name}_{chosen_sheet}"

new_file_sig = f"{active_file_name}_{len(raw_df)}"
if st.session_state.get("current_file_sig") != new_file_sig:
    st.session_state["current_file_sig"] = new_file_sig
    st.session_state["saved_results"] = {}
    st.session_state["pipeline_logs"] = []
    st.session_state["chat_history"] = []
    st.session_state["chat_popup_mode"] = False
    st.session_state["consistency_data"] = None

with st.sidebar:
    st.header("⚙️ 앱 화면 및 환경 설정")
    render_sidebar_guide()

    theme_sel = st.radio(
        "화면 테마 변경",
        options=["☀️ 화이트 모드", "🌙 다크 모드"],
        index=1 if st.session_state["ui_dark_mode"] else 0,
        horizontal=True
    )
    new_is_dark = theme_sel == "🌙 다크 모드"
    if new_is_dark != st.session_state["ui_dark_mode"]:
        st.session_state["ui_dark_mode"] = new_is_dark
        _apply_theme_to_toml(is_dark=new_is_dark)
        st.rerun()

    if st.button("🔄 업로드 파일 & 전체 입력 초기화", key="sidebar_reset_all", type="primary", width="stretch"):
        reset_all_inputs_and_files()
        st.rerun()

    st.divider()

    with st.expander("📜 과거 분석 기록 북마크 불러오기", expanded=False):
        history_real = load_history_bookmarks(HISTORY_FILE_PATH_REAL)
        history_sample = load_history_bookmarks(HISTORY_FILE_PATH_SAMPLE)

        hist_tab1, hist_tab2 = st.tabs(["🏢 실무 데이터 기록", "💡 샘플 데이터 기록"])


        def _short_hist_file_name(name: str, max_len: int = 22) -> str:
            """사이드바 폭에서 잘리지 않도록 파일명 축약 (시트 접미사 '_ALL' 제거, 확장자 배지 제거, 가운데 생략)"""
            s = str(name or "")
            for prefix in ("📊 [Excel] ", "📈 [CSV] ", "📄 [Word] ", "📝 [TXT] ", "📝 [HWP] ", "📁 "):
                s = s.replace(prefix, "")
            if s.endswith("_ALL"):
                s = s[:-4]
            if len(s) > max_len:
                keep_tail = 8
                s = s[: max_len - keep_tail - 1] + "…" + s[-keep_tail:]
            return s

        def _render_history_tab(h_list, is_sample, tgt_path):
            if not h_list:
                st.caption("저장된 과거 분석 기록이 없습니다.")
            else:
                folder_groups = {}
                for h in h_list:
                    folder_groups.setdefault(h["folder"], []).append(h)

                # 폴더 목록: 만든 순서(저장 순서) -> 이름순(대소문자 무시), '기타'는 맨 뒤
                folder_names = sorted((f for f in folder_groups if f != "기타"), key=lambda f: str(f).casefold())
                if "기타" in folder_groups:
                    folder_names.append("기타")

                selected_folder = st.selectbox(
                    "📂 폴더 선택",
                    options=folder_names,
                    format_func=lambda f: f"{f} ({len(folder_groups[f])}건)",
                    key=f"hist_f_{is_sample}",
                )
                if selected_folder:
                    items = folder_groups[selected_folder]
                    items.sort(key=lambda x: x["id"], reverse=True)

                    # 라벨은 짧게(월-일 시:분 · 축약 파일명), 전체 정보는 선택 박스 아래 캡션으로 표시
                    item_options = {h["id"]: f"{h['id'][5:16]} · {_short_hist_file_name(h['file_name'])}" for h in items}
                    selected_id = st.selectbox("📝 불러올 분석 기록 선택", options=list(item_options.keys()), format_func=lambda x: item_options[x], key=f"hist_i_{is_sample}")

                    sel_h = next((h for h in items if h["id"] == selected_id), None)
                    if sel_h:
                        model_names = ", ".join(MODEL_LABELS.get(m, m).split("(")[0].strip() for m in (sel_h.get("results") or {}).keys()) or "-"
                        st.caption(
                            f"🕒 {sel_h['id'][:19]}  \n"
                            f"📄 {sel_h.get('file_name', '-')}  \n"
                            f"🎚️ 기준 {sel_h.get('threshold', 1.5)}% · 🔎 {sel_h.get('filter') or '전체 조회'}  \n"
                            f"🤖 {model_names}"
                        )

                    if st.button("▶️ 선택한 기록 불러오기", width="stretch", key=f"hist_btn_{is_sample}"):
                        chosen = next(h for h in items if h["id"] == selected_id)

                        df_restored = pd.DataFrame(chosen["target_df"]).convert_dtypes()
                        st.session_state["last_analyzed_df"] = df_restored
                        st.session_state["last_summary_df"] = df_restored.astype(object).describe(include="all").fillna("")

                        res_aux = {}
                        for k, v in chosen.get("aux_sheets", {}).items():
                            res_aux[k] = pd.DataFrame(v).convert_dtypes()

                        st.session_state["last_aux_sheets"] = res_aux
                        st.session_state["saved_results"] = chosen["results"]
                        st.session_state["pipeline_logs"] = chosen.get("logs", [])
                        st.session_state["last_filter_text"] = chosen.get("filter", "")

                        st.session_state["bookmark_folder_name"] = chosen["folder"]
                        st.session_state["use_sample_data"] = is_sample
                        st.session_state["history_view_mode"] = True
                        st.success(f"✅ [{selected_folder}] 폴더의 기록 복원 완료!")


        with hist_tab1:
            _render_history_tab(history_real, is_sample=False, tgt_path=HISTORY_FILE_PATH_REAL)
        with hist_tab2:
            _render_history_tab(history_sample, is_sample=True, tgt_path=HISTORY_FILE_PATH_SAMPLE)

        st.markdown("<br>", unsafe_allow_html=True)
        if st.button("⚙️ 관리자 모드 (기록 대량 삭제)", type="secondary", width="stretch"):
            show_admin_dashboard()

    if st.session_state["saved_results"]:
        if st.button("🗑️ 화면 AI 결과만 비우기", key="sidebar_reset_res", width="stretch"):
            st.session_state["saved_results"] = {}
            st.session_state["pipeline_logs"] = []
            st.rerun()

    st.divider()
    run_type = st.radio("실행 방식 선택", options=["다중 모델 동시 비교 (PoC)", "단일 모델 실행"], index=1)

    has_env_file = os.path.exists(".env")

    if run_type == "다중 모델 동시 비교 (PoC)":
        if not has_env_file:
            st.warning('⚠️ 외부 API 모델 사용 시 별도 키 입력이 필요합니다. 아래 [하이브리드 모드]를 활성화해주세요.')

    st.markdown("---")
    st.markdown("##### ⚙️ 분석 AI 모델 선택")

    if run_type == "다중 모델 동시 비교 (PoC)":
        selected_models = st.multiselect(
            "비교할 AI 모델을 고르세요 (여러 개를 동시에 실행)",
            options=list(MODEL_LABELS.keys()),
            default=["local_ollama"],
            format_func=lambda x: MODEL_LABELS[x]
        )
    else:
        selected_model_single = st.selectbox(
            "사용할 AI 모델",
            options=list(MODEL_LABELS.keys()),
            index=list(MODEL_LABELS.keys()).index("local_ollama"),
            format_func=lambda x: MODEL_LABELS[x]
        )
        selected_models = [selected_model_single]

    with st.expander("🔑 외부 클라우드 API 연동 (하이브리드 모드)", expanded=not has_env_file):
        if has_env_file:
            st.success("✅ `.env` 파일이 감지되었습니다. 저장된 기본 키를 사용합니다.")
        st.markdown(
            "<span style='font-size: 0.85rem; color: #64748b;'>"
            "사내망 외 환경에서 클라우드 AI를 테스트할 때 사용합니다.<br>"
            "여기에 입력된 키는 <b>현재 브라우저 세션에서만 사용</b>되며 다른 사용자와 공유되지 않습니다 (새로고침 시 소멸)."
            "</span>", unsafe_allow_html=True
        )


        # 이전: 입력 키를 os.environ에 저장 -> 서버 프로세스 전체(모든 사용자)가 같은 키를 쓰고 종료 전까지 남음.
        #       또 GEMINI_API_KEY로 저장했지만 llm.py는 GOOGLE_API_KEY만 읽어 Gemini 키가 무시됨.
        # 수정: session_state(temp_groq_key / temp_gemini_key)에만 두고, 호출 시 call_llm(api_keys=...)로 전달.
        st.text_input("Groq API Key (선택):", type="password", key="temp_groq_key", placeholder="gsk_...")
        st.text_input("Gemini API Key (선택):", type="password", key="temp_gemini_key", placeholder="AIzaSy...")

        if st.session_state.temp_groq_key.strip():
            st.success("✅ Groq API 임시 활성화 됨 (이 세션 전용)")
        if st.session_state.temp_gemini_key.strip():
            st.success("✅ Gemini API 임시 활성화 됨 (이 세션 전용)")

    st.divider()
    st.subheader("🎚️ 사내 품질 기준값 설정")

    # 이전: 정수 슬라이더(0~100, 기본 50) -> 제조 데이터 기준 1.5%를 설정할 수 없었음.
    # 수정: 0.5 단위 실수 슬라이더, 데이터 유형별 기본값(제조 불량률 1.5% / 그 외 미기입·FAIL 비율 50%)
    _is_mfg_data = len(raw_df) > 0 and is_manufacturing_df(raw_df)
    defect_threshold = st.slider(
        "사내 관리 기준값 / 임계치 (%)",
        min_value=0.0,
        max_value=100.0,
        value=float(DEFAULT_DEFECT_THRESHOLD) if _is_mfg_data else 50.0,
        step=0.5,
        key=f"defect_threshold_{'mfg' if _is_mfg_data else 'general'}",
        help=TERM_HELP["기준값"],
    )

    fail_rate_val = 0.0
    if 'target_df' in locals() and target_df is not None and len(target_df) > 0:
        if "불량수" in target_df.columns and "생산량" in target_df.columns:
            _p_sum = target_df["생산량"].sum()
            fail_rate_val = round((target_df["불량수"].sum() / _p_sum * 100), 1) if _p_sum > 0 else 0.0
        else:
            _f_cnt = sum(1 for c in target_df.columns for v in target_df[c].astype(str) if 'FAIL' in v.upper() or '빨강' in v or '확인 필요' in v)
            fail_rate_val = min(100.0, round((_f_cnt / len(target_df)) * 100, 1))

    if fail_rate_val >= 70.0:
        st.error(f"🚨 [사내 기준 초과] 현재 Fail 비율({fail_rate_val}%)이 비정상적으로 높습니다.")
        if st.button("🔍 AI 원인 집중 분석 실행 (빈칸 누락 집중 검수)"):
            analysis_prompt = """
            현재 데이터 검증 결과, Fail 비율이 70%를 초과했습니다. 아래 규칙에 따라 분석해 주세요.
            1. 'N/A' 또는 '미실행' 항목은 예외 처리이므로 결함 원인에서 제외.
            2. 단, '빈칸(Blank)' 데이터는 작성 누락 결함이므로 최우선 분석.
            3. 어느 모듈에서 Fail 및 빈칸 누락이 집중되었는지 3줄 이내 요약.
            """
            st.session_state["nl_q_input"] = analysis_prompt
            st.session_state["chat_popup_mode"] = True
            st.rerun()

    st.caption(
        f"현재 기준: **{defect_threshold}%** "
        f"(바꾸면 맨 위 '한눈에 보기'·통계표·엑셀/워드 요약이 바로 **{defect_threshold}%** 기준으로 바뀝니다)"
    )
    st.divider()

    st.subheader("📚 사내 규정 참고 (선택)")
    rag_files = st.file_uploader(
        "AI가 리포트를 쓸 때 참고할 사내 규정서·회의록(Word, TXT, HWP)을 올려 주세요.",
        type=["docx", "txt", "hwp"],
        accept_multiple_files=True,
        key="rag_uploader"
    )

    rag_knowledge_text = ""
    if not rag_files and st.session_state.get("use_sample_data"):
        sample_dir = Path("sample_file")
        if sample_dir.exists() and sample_dir.is_dir():
            sample_rag_docs = [
                str(sample_dir / f.name) for f in sample_dir.iterdir()
                if f.name.startswith("sample_") and f.name.endswith(('.docx', '.txt', '.hwp'))
            ]
            if sample_rag_docs:
                fake_rag_files = [FakeUploadedFile(p) for p in sample_rag_docs]
                rag_knowledge_text = extract_knowledge_text(fake_rag_files)
                st.success(f"✅ [샘플 모드] 샘플 참고 문서 {len(sample_rag_docs)}개를 AI가 함께 읽습니다")
    elif rag_files:
        rag_knowledge_text = extract_knowledge_text(rag_files)
        st.success(f"✅ 참고 문서 {len(rag_files)}개를 AI가 함께 읽습니다")

    st.divider()
    ollama_models = _cached_ollama_models()
    with st.expander("🖥️ 로컬 Ollama 상세 설정 & 모델 안내 (클릭)", expanded=False):
        st.markdown(
            "**왜 로컬 모델(Ollama)을 쓰나요?**\n"
            "- 사내 기밀 데이터 외부 유출 0% (완전 오프라인 구동)\n"
            "- API 비용 0원, 무제한 사용 가능\n\n"
            "**모델별 특징:**\n"
            "- `7B / 8B`: 데이터 분석 및 리포트 작성 품질이 가장 우수한 표준 모델\n"
            "- `3B / 4B`: 사양 낮은 PC에서 빠른 속도를 원할 때 쓰는 경량 모델"
        )
        # 이전: os.environ["LOCAL_MODEL_NAME"]에 저장 -> 다른 사용자가 바꾸면 내 분석 모델도 바뀜. 세션 값으로만 보관.
        st.selectbox("구동할 로컬 모델 변경", options=ollama_models, index=0, key="local_model_choice")

pipeline_slot = st.empty()

is_history_loaded = False
if not uploaded_files and st.session_state.get("history_view_mode") and st.session_state.get("last_analyzed_df") is not None:
    raw_df = st.session_state["last_analyzed_df"]
    aux_sheets = st.session_state["last_aux_sheets"]
    is_history_loaded = True

if not is_history_loaded and ((not uploaded_files and not st.session_state.get("use_sample_data")) or len(raw_df) == 0):
    pipeline_slot.markdown(
        build_pipeline_status_html(has_file=False, has_query_df=False, saved_results={}),
        unsafe_allow_html=True,
    )
    st.info("👆 위에서 분석할 파일을 올리거나, '💡 샘플 데이터로 먼저 체험해 보기'에서 샘플을 셋업하세요. 예전 결과는 왼쪽 '📜 과거 분석 기록'에서 불러올 수 있습니다. 처음이면 맨 위 '🎓 사용법'을 눌러 보세요.")
else:
    if aux_sheets:
        with st.expander(f"📎 보조 시트({', '.join(aux_sheets.keys())}) 원문 보기 (메인 집계 건수 오염 방지를 위해 자동 분리됨)", expanded=False):
            for a_name, a_df in aux_sheets.items():
                st.markdown(f"**■ 시트명: `{a_name}`**")
                st.dataframe(style_dataframe_with_colors(a_df), width="stretch", hide_index=True)

    pipeline_slot.markdown(
        build_pipeline_status_html(
            has_file=True,
            has_query_df=len(raw_df) > 0,
            saved_results=st.session_state.get("saved_results", {}),
        ),
        unsafe_allow_html=True,
    )

    # 피드백 반영: 판정은 '한눈에 보기' 한 곳에서만 보여 줌 (요약 > 주요 문제 > 개선할 부분)
    # 분석 전에는 원본 데이터 숫자로, 분석 후에는 분석한 데이터 + AI 리포트 4번 즉시 조치로 채움
    _saved_res = st.session_state.get("saved_results") or {}
    _glance_df = st.session_state.get("last_analyzed_df") if _saved_res else None
    if _glance_df is None or len(_glance_df) == 0:
        _glance_df, _glance_report, _meta = raw_df, "", "아직 AI 분석 전입니다. 숫자는 올린 데이터 전체 기준입니다."
    else:
        _first = next(iter(_saved_res.values()))
        _glance_report = _first.get("report", "")
        _meta = (
            f"분석 일시 {_first.get('analyzed_at', '-')} · 분석한 데이터 {len(_glance_df):,}건"
            f" · 조회 조건: {st.session_state.get('last_filter_text') or '전체'}"
            f" · 모델: {', '.join(MODEL_LABELS.get(m, m) for m in _saved_res)}"
        )
    try:
        _glance = build_glance(
            _glance_df, defect_threshold, _glance_report,
            tables=_stat_tables_cached(_glance_df, aux_sheets, defect_threshold),
        )
        render_glance(_glance, meta=_meta, is_dark=st.session_state.get("ui_dark_mode", False))
    except Exception as _e:
        # 요약 계산이 실패해도 화면 전체가 멈추지 않도록 예전 판정 배너로 대신 표시
        st.caption(f"요약을 만들지 못해 기본 판정으로 표시합니다 ({type(_e).__name__})")
        st.warning(evaluate_threshold_verdict(raw_df, threshold=defect_threshold))

    render_reading_guide(expanded=bool(st.session_state.get("use_sample_data")))
    render_validation_banner(raw_df, threshold=defect_threshold, show_verdict=False)

    if st.session_state.get("pipeline_logs"):
        with st.expander("📋 단계별 진행 기록 보기", expanded=False):
            for log_line in st.session_state["pipeline_logs"]:
                st.markdown(f"- {log_line}")

    st.subheader("1️⃣ 데이터 조회 (원하는 데이터만 골라서 보기)")
    tab_nl, tab_kw, tab_sql = st.tabs(["🤖 말로 조회하기", "🔍 키워드로 거르기", "🗄️ SQL 직접 입력 (고급)"])

    active_filter_text = ""

    with tab_nl:
        # 피드백 반영: 생산 데이터인데 TC용 예시(Procedure 미기입)가 나오던 문제 -> 올린 데이터로 예시를 만듦
        _qe_key = ("query_examples", st.session_state.get("current_file_sig"))
        _query_examples = st.session_state.get("_query_examples_cache", {}).get(_qe_key)
        if _query_examples is None:
            try:
                _query_examples = suggest_queries(raw_df)
            except Exception:
                _query_examples = []
            st.session_state["_query_examples_cache"] = {_qe_key: _query_examples}
        st.caption(
            "💡 이 데이터에 맞는 입력 예시: " + (", ".join(f"**`{q}`**" for q in _query_examples) or "**`상위 30건`**")
        )
        nl_question = st.text_input("조회 조건을 자연어로 입력하세요 (비워두면 제한 없이 전체 데이터를 조회합니다):", value="", key="nl_q_input")
        auto_sql = build_smart_sql(nl_question, raw_df, TABLE_NAME)
        with st.expander("🔧 자동으로 만든 조회문(SQL)과 칸 목록 보기", expanded=False):
            st.caption(f"칸 목록: `{list(raw_df.columns)}`")
            st.code(auto_sql, language="sql")

        if is_history_loaded:
            df = raw_df
            st.success("✅ [과거 기록 복원 모드] DB 쿼리 실행 없이 저장된 과거 데이터를 즉시 렌더링합니다.")
            st.dataframe(style_dataframe_with_colors(df), width="stretch", hide_index=True)
        else:
            try:
                df = run_sql_query(auto_sql, db_path=_active_db_path())
                st.success(f"✅ 전체 **{len(raw_df):,}건** 중 **{len(df):,}건** 조회됨")
                with st.expander(f"📄 조회된 데이터 표 보기 ({len(df):,}건)", expanded=False):
                    st.dataframe(style_dataframe_with_colors(df), width="stretch", hide_index=True)
                if nl_question.strip():
                    active_filter_text = nl_question.strip()
            except Exception as e:
                # 이전: 오류를 표시하지 않고 전체 데이터를 보여줘, 조건이 적용된 것처럼 보였음
                df = raw_df
                st.warning(f"⚠️ 자동 SQL 실행에 실패해 전체 데이터({len(raw_df):,}건)를 표시합니다. 조건을 바꿔 보세요. (오류: {e})")

    with tab_kw:
        c1, c2 = st.columns([3, 1])
        _kw_eg = ", ".join(q for q in _query_examples if "미기입" not in q and "상위" not in q and "조회" not in q) or "키워드1, 키워드2"
        kw_input = c1.text_input(f"검색 키워드 입력 (쉼표 `,` 구분, 예: `{_kw_eg}`)", value="", key="kw_q_input")
        match_type = c2.radio("조건", options=["OR (하나라도 포함)", "AND (모두 포함)"], horizontal=True)
        if not is_history_loaded and kw_input.strip():
            df = filter_by_keywords(raw_df, kw_input, match_all=match_type.startswith("AND"))
            active_filter_text = f"키워드({kw_input.strip()})"
            st.success(f"✅ 키워드로 **{len(df):,}건** 조회됨")
        with st.expander(f"📄 조회된 데이터 표 보기 ({len(df):,}건)", expanded=False):
            st.dataframe(style_dataframe_with_colors(df), width="stretch", hide_index=True)

    with tab_sql:
        sql_input = st.text_area("수동 SQL 입력", value=auto_sql, height=80)
        if st.button("▶️ 수동 SQL 실행"):
            try:
                df = run_sql_query(sql_input, db_path=_active_db_path())
                st.success(f"쿼리 실행 성공: {len(df):,}건 조회됨")
                st.dataframe(style_dataframe_with_colors(df), width="stretch", hide_index=True)
            except Exception as e:
                st.error(f"오류: {e}")

        active_db_path = _active_db_path()
        if active_db_path.exists():
            dl_c1, dl_c2 = st.columns(2)
            with dl_c1:
                with open(active_db_path, "rb") as f:
                    st.download_button(
                        label="💾 데이터베이스 파일 (.db) 다운로드",
                        data=f,
                        file_name=_active_db_download_name(),
                        mime="application/octet-stream",
                        width="stretch",
                    )
            with dl_c2:
                # .sql 덤프(DB 전체 iterdump)를 매 실행마다 만들던 것 -> DB 내용/SQL이 같으면 재사용
                _dump_key = (st.session_state.get("_db_synced_key"), active_db_path.stat().st_mtime_ns, sql_input)
                _dump_cache = st.session_state.get("_sql_dump_cache")
                if _dump_cache and _dump_cache[0] == _dump_key:
                    sql_dump_bytes = _dump_cache[1]
                else:
                    sql_dump_bytes = export_db_to_sql_script(current_sql=sql_input, db_path=active_db_path)
                    st.session_state["_sql_dump_cache"] = (_dump_key, sql_dump_bytes)
                st.download_button(
                    label="📝 Notepad++ 조회용 SQL 덤프 (.sql) 다운로드",
                    data=sql_dump_bytes,
                    file_name="internal_analysis_dump.sql",
                    mime="application/sql",
                    type="primary",
                    width="stretch",
                )

    target_df = df if len(df) > 0 else raw_df
    summary_df = target_df.astype(object).describe(include="all").fillna("")
    st.divider()

    render_visualization_fragment(target_df, aux_sheets, defect_threshold)
    st.divider()
    render_agent_analysis_section(
        target_df, raw_df, summary_df, selected_models, active_filter_text, aux_sheets, defect_threshold, pipeline_slot, rag_knowledge_text
    )
    st.divider()
    render_advanced_extensions_hub(target_df, raw_df, active_filter_text, aux_sheets, defect_threshold, rag_knowledge_text)
