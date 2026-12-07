import streamlit as st
import pandas as pd
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import re
import io
import json
from html import escape
from pathlib import Path
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
import plotly.express as px

from data_agent.config import MODEL_LABELS, DEFAULT_DEFECT_THRESHOLD, DISTINCT_PALETTE
from data_agent.llm import call_llm
from data_agent.excel_exporter import build_korean_stat_tables, evaluate_threshold_verdict, export_analysis_to_excel, export_combined_analysis_to_excel, export_analysis_to_docx, export_combined_analysis_to_docx, parse_report_into_sections
from data_agent.tools.visualizer import is_manufacturing_df, render_smart_charts, render_validation_banner
from data_agent.graph import build_agent_graph
from data_agent.ui.components import _build_compact_sample_str, style_dataframe_with_colors, get_file_type_badge, build_pipeline_status_html
# ---------------------------------------------------------
# 🟢 북마크(기록) 처리 함수
# ---------------------------------------------------------
HISTORY_FILE_PATH_REAL = Path("history_real.json")
HISTORY_FILE_PATH_SAMPLE = Path("history_sample.json")

def load_history_bookmarks(target_path: Path) -> list:
    if not target_path.exists():
        return []
    try:
        with open(target_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except:
        return []

def save_to_history_bookmark(folder_name: str, file_name: str, active_filter: str, threshold: float, saved_res: dict, target_df: pd.DataFrame, aux_sheets: dict, pipeline_logs: list, sample_path: Path = HISTORY_FILE_PATH_SAMPLE, real_path: Path = HISTORY_FILE_PATH_REAL):
    tgt_path = sample_path if st.session_state.get("use_sample_data") else real_path
    history = load_history_bookmarks(tgt_path)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    folder_tag = folder_name.strip() if folder_name.strip() else "기타"

    df_json = target_df.to_dict(orient="records")
    aux_json = {k: v.to_dict(orient="records") for k, v in aux_sheets.items()}

    clean_res = {}
    for m, r in saved_res.items():
        clean_res[m] = {k: v for k, v in r.items() if k not in ["excel_bytes", "docx_bytes"]}

    entry = {
        "id": now_str,
        "folder": folder_tag,
        "file_name": file_name,
        "filter": active_filter,
        "threshold": threshold,
        "results": clean_res,
        "target_df": df_json,
        "aux_sheets": aux_json,
        "logs": pipeline_logs
    }
    history.append(entry)
    with open(tgt_path, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)

def batch_delete_history_bookmarks(tgt_path: Path, ids_to_delete: list):
    history = load_history_bookmarks(tgt_path)
    history = [h for h in history if h["id"] not in ids_to_delete]
    with open(tgt_path, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)

def _detect_mentioned_columns(query_str: str, df_columns: list) -> list:
    q_low = query_str.lower()
    q_norm = re.sub(r"[\s_\-]+", "", q_low)

    alias_map = {
        "procedure": ["procedure", "절차", "수행절차", "테스트절차"],
        "expectedresult": ["expected result", "expected", "기대결과", "예상결과", "판정기준", "pass/fail criteria"],
        "precondition": ["precondition", "pre-condition", "사전조건", "전제조건"],
        "description": ["description", "설명", "상세설명"],
        "actualresult": ["actual result", "actual", "실제결과"],
        "executionstatus": ["execution status", "status", "실행상태", "판정상태"],
        "priority": ["priority", "우선순위", "중요도"],
        "category": ["category", "카테고리", "분류"],
        "title": ["title", "제목", "테스트케이스명"],
    }

    matched_cols = []
    for col in df_columns:
        c_str = str(col).strip()
        c_low = c_str.lower()
        c_norm = re.sub(r"[\s_\-]+", "", c_low)
        if not c_norm or c_low in ("id", "tc id", "번호", "시트명", "파일명"):
            continue
        if c_low in q_low or c_norm in q_norm:
            matched_cols.append(col)
            continue
        for key_norm, aliases in alias_map.items():
            if key_norm in c_norm:
                if any(a in q_low for a in aliases):
                    matched_cols.append(col)
                    break

    return list(dict.fromkeys(matched_cols))

def build_smart_sql(nl_query: str, df: pd.DataFrame, table_name: str) -> str:
    if not nl_query or not nl_query.strip():
        return f"SELECT * FROM {table_name};"

    q = nl_query.strip()
    if q.replace(" ", "").lower() in ("전체", "전체조회", "전체데이터", "모두조회", "다보여줘", "전체보여줘", "all"):
        return f"SELECT * FROM {table_name};"

    limit_val = None
    limit_match = re.search(r"(?:상위\s*|최대\s*|limit\s*)?(\d+)\s*(?:건|개|행|줄)(?:\s*만|\s*조회|\s*보여|\s*출력)?", q, re.IGNORECASE)
    if not limit_match:
        limit_match = re.search(r"limit\s+(\d+)", q, re.IGNORECASE)
    if limit_match:
        limit_val = int(limit_match.group(1))
        q_without_limit = (q[:limit_match.start()] + " " + q[limit_match.end():]).strip()
    else:
        q_without_limit = q

    order_clause = ""
    num_cols = df.select_dtypes(include=["number"]).columns.tolist()
    if any(k in q_without_limit for k in ["높은 순", "높은순", "많은 순", "많은순", "큰 순", "내림차순", "낮은 순", "낮은순", "적은 순", "오름차순", "정렬"]):
        is_asc = any(k in q_without_limit for k in ["낮은", "적은", "작은", "오름차순", "asc"])
        direction = "ASC" if is_asc else "DESC"
        sort_col = next((c for c in df.columns if str(c).lower() in q_without_limit.lower()), None)
        if sort_col is None and num_cols:
            for c in num_cols:
                if ("불량" in q_without_limit and "불량" in str(c)) or ("생산" in q_without_limit and "생산" in str(c)):
                    sort_col = c
                    break
            sort_col = sort_col or num_cols[0]
        if sort_col:
            order_clause = f' ORDER BY "{sort_col}" {direction}'

    rem_cleaned = re.sub(
        r"(전체|조회|해줘|보여줘|찾아줘|출력|데이터|만|에서|중|높은\s*순|많은\s*순|낮은\s*순|적은\s*순|내림차순|오름차순|정렬)",
        "",
        q_without_limit,
    ).strip()
    if not rem_cleaned and (limit_val is not None or order_clause):
        sql = f"SELECT * FROM {table_name}{order_clause}"
        return f"{sql} LIMIT {limit_val};" if limit_val else f"{sql};"

    if any(k in q_without_limit.lower() for k in ["미기입", "미기재", "빈칸", "공란", "누락", "미실행", "not run", "n/a"]):
        mentioned_cols = _detect_mentioned_columns(q_without_limit, list(df.columns))
        check_cols = mentioned_cols if mentioned_cols else [
            c for c in df.columns if str(c).lower() not in ("_polarion", "id", "tc id", "번호", "시트명", "파일명")
        ]
        if any(k in q_without_limit.lower() for k in ["미실행", "not run"]):
            conds = [f"UPPER(\"{c}\") LIKE '%NOT RUN%' OR \"{c}\" LIKE '%미실행%'" for c in check_cols]
        elif "n/a" in q_without_limit.lower():
            conds = [f"UPPER(\"{c}\") = 'N/A'" for c in check_cols]
        else:
            conds = [f"\"{c}\" = '-' OR \"{c}\" = '' OR \"{c}\" LIKE '%[빈칸%'" for c in check_cols]
        sql = f"SELECT * FROM {table_name} WHERE (" + " OR ".join(conds) + f"){order_clause}"
        return f"{sql} LIMIT {limit_val};" if limit_val else f"{sql};"

    is_negation = any(k in q_without_limit for k in ["빼고", "제외", "아닌", "말고"])
    col_matches: dict[str, list[str]] = {}
    str_cols = df.select_dtypes(include=["object", "category"]).columns.tolist()

    for col in str_cols:
        matched_vals = []
        for val in df[col].dropna().astype(str).unique():
            val_clean = re.sub(r"\s*\[[^\]]+\]", "", str(val)).strip()
            if not val_clean or val_clean == "-" or len(val_clean) > 45:
                continue
            if val_clean.lower() in q_without_limit.lower() or f"{val_clean}{col}".lower() in q_without_limit.lower():
                matched_vals.append(val_clean)
        if matched_vals:
            col_matches[col] = list(dict.fromkeys(matched_vals))

    where_clauses = []
    for col, vals in col_matches.items():
        if is_negation:
            and_not = " AND ".join(f"\"{col}\" NOT LIKE '%{v}%'" for v in vals)
            where_clauses.append(f"({and_not})")
        else:
            or_part = " OR ".join(f"\"{col}\" LIKE '%{v}%'" for v in vals)
            where_clauses.append(f"({or_part})")

    sql = f"SELECT * FROM {table_name}"
    if where_clauses:
        sql += " WHERE " + " AND ".join(where_clauses)
    sql += order_clause
    if limit_val is not None:
        sql += f" LIMIT {limit_val}"
    sql += ";"
    return sql

def generate_smart_assistant_question(
        target_df: pd.DataFrame,
        raw_df: pd.DataFrame,
        user_filter_text: str,
        threshold: float = DEFAULT_DEFECT_THRESHOLD,
) -> str:
    scope_title = ""
    if user_filter_text and user_filter_text.strip():
        scope_title = f"검색 조건 [{user_filter_text.strip()}] (총 {len(target_df):,}건)"
    else:
        scope_title = f"전체 조회 데이터 (총 {len(target_df):,}건)"

    return (
        f"{scope_title} 데이터를 바탕으로 "
        f"① 실제 항목별 핵심 현황 및 사내 기준({threshold}%) 비교, "
        f"② 주요 리스크 및 원인 진단, ③ 실무 조치 제안(24h/1개월)을 정리해 줘."
    )

def fetch_related_news_links(query_keyword: str, max_items: int = 4) -> list[dict[str, str]]:
    encoded = urllib.parse.quote(query_keyword)
    rss_url = f"https://news.google.com/rss/search?q={encoded}&hl=ko&gl=KR&ceid=KR:ko"
    articles = []
    try:
        req = urllib.request.Request(rss_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            xml_bytes = resp.read()
        root = ET.fromstring(xml_bytes)
        for item in root.findall(".//item")[:max_items]:
            title = item.findtext("title", default="관련 뉴스 기사")
            link = item.findtext("link", default="#")
            pub_date = item.findtext("pubDate", default="")[:16]
            articles.append({"title": title, "link": link, "date": pub_date})
    except Exception:
        pass
    return articles

def render_related_links_box(target_df: pd.DataFrame):
    search_query = "사내 데이터 품질 관리 자동화"
    with st.expander(f"🌐 분석 데이터 연관 뉴스 & 외부 기술 자료 링크 자동 추천 (키워드: `{search_query}`)", expanded=False):
        custom_kw = st.text_input("🔎 연관 뉴스/기술자료 검색 키워드 (직접 수정 가능):", value=search_query)
        news_items = fetch_related_news_links(custom_kw, max_items=4)

        c_news, c_ref = st.columns([2, 1])
        with c_news:
            st.markdown("**📰 실시간 연관 뉴스 헤드라인**")
            if news_items:
                for item in news_items:
                    st.markdown(f"- 🔗 [{item['title']}]({item['link']}) `{item['date']}`")
        with c_ref:
            q_enc = urllib.parse.quote(custom_kw)
            st.markdown("**📚 전문 기술 자료 & 포털 원클릭 검색**")
            st.markdown(f"- 🟢 [네이버 뉴스](https://search.naver.com/search.naver?where=news&query={q_enc})\n- 🔵 [구글 뉴스](https://news.google.com/search?q={q_enc}&hl=ko&gl=KR)")

def _filter_within_target_df(user_q: str, target_df: pd.DataFrame) -> pd.DataFrame:
    if target_df is None or len(target_df) == 0 or not user_q.strip():
        return pd.DataFrame()
    return target_df.head(5) # 간소화

def _execute_chat_turn(user_q: str, chat_model: str, target_df: pd.DataFrame, raw_df: pd.DataFrame, active_filter_text: str, stat_summary_str: str, verdict_now: str, defect_threshold: float, rag_knowledge_text: str):
    st.session_state["chat_history"].append({"role": "user", "content": user_q})
    ans_text, ans_el = call_llm(user_q, mode=chat_model, knowledge_context=rag_knowledge_text)
    st.session_state["chat_history"].append({
        "role": "assistant",
        "content": f"**{chat_model}** (`{ans_el}초`)\\n\\n{ans_text}",
        "matched_df": None,
    })

def render_chat_messenger_ui(target_df: pd.DataFrame, raw_df: pd.DataFrame, active_filter_text: str, aux_sheets: dict[str, pd.DataFrame], defect_threshold: float, rag_knowledge_text: str, key_suffix: str = "inline", chat_height: int = 380):
    st.info("채팅 UI 로드됨")

def render_floating_popup_chat_window(target_df: pd.DataFrame, raw_df: pd.DataFrame, active_filter_text: str, aux_sheets: dict[str, pd.DataFrame], defect_threshold: float, rag_knowledge_text: str):
    st.info("팝업 UI 로드됨")

def export_consistency_benchmark_to_docx(target_df: pd.DataFrame, c_data: dict, defect_threshold: float) -> bytes:
    # 3회 반복 검증 결과 docx 추출 모의
    from docx import Document
    doc = Document()
    doc.add_heading("3회 반복 검증 리포트", 0)
    output = io.BytesIO()
    doc.save(output)
    return output.getvalue()

def show_model_visual_popup(m_code: str, res_item: dict, popup_df: pd.DataFrame, defect_threshold: float):
    st.info(f"{m_code} 시각화 팝업 열림")

@st.fragment
def render_visualization_fragment(
        target_df: pd.DataFrame,
        aux_sheets: dict[str, pd.DataFrame],
        defect_threshold: float,
):
    st.subheader("2️⃣ 조회된 데이터 다차원 시각화 & 한글 기초통계 집계")
    v_tab1, v_tab2, v_tab3 = st.tabs([
        "🎯 핵심 다차원 대시보드 (TOP 순위·시나리오 그룹핑·사내 기준선 자동 연동)",
        "🛠️ 자유 조합 커스텀 차트 (모든 엑셀/CSV/문서 범용)",
        f"📋 한글 기초통계 & 미기입 TC ID 전수 명단 (기준 {defect_threshold}%)",
    ])

    with v_tab1:
        render_smart_charts(target_df, key_prefix="main_dash", defect_threshold=defect_threshold)

    with v_tab2:
        num_cols = target_df.select_dtypes(include=["number"]).columns.tolist()
        all_cols = target_df.columns.tolist()
        if len(target_df) > 0:
            c1, c2, c3, c4 = st.columns(4)
            default_x = next((i for i, c in enumerate(all_cols) if c in ["Sub System", "Category", "Domain", "App", "라인"]), 0)
            x_col = c1.selectbox("X축 (기준 항목)", options=all_cols, index=default_x, key="frag_x")
            y_options = ["(건수 집계 - COUNT)"] + num_cols
            y_sel = c2.selectbox("Y축 (집계 대상)", options=y_options, index=0 if not num_cols else min(1, len(y_options) - 1), key="frag_y")
            color_options = ["(색상 분류 없음)"] + all_cols
            color_sel = c3.selectbox("색상 구분 (세부 분류)", options=color_options, index=0, key="frag_color")
            agg_func = c4.selectbox(
                "집계 방식",
                options=["건수 (COUNT)", "합계 (SUM)", "평균 (MEAN)"] if num_cols else ["건수 (COUNT)"],
                key="frag_agg",
            )

            color_col = None if color_sel == "(색상 분류 없음)" else color_sel
            grp_cols = [x_col] + ([color_col] if color_col and color_col != x_col else [])

            if y_sel == "(건수 집계 - COUNT)" or "건수" in agg_func:
                custom_df = target_df.groupby(grp_cols, as_index=False).size()
                custom_df.columns = grp_cols + ["건수"]
                y_plot = "건수"
            elif "합계" in agg_func:
                custom_df = target_df.groupby(grp_cols, as_index=False)[y_sel].sum()
                y_plot = y_sel
            else:
                custom_df = target_df.groupby(grp_cols, as_index=False)[y_sel].mean().round(2)
                y_plot = y_sel

            custom_df = custom_df.sort_values(by=y_plot, ascending=False).head(30)
            fig_custom = px.bar(
                custom_df, x=x_col, y=y_plot, color=color_col or x_col, barmode="group",
                text_auto=True, color_discrete_sequence=DISTINCT_PALETTE,
                title=f"[{x_col}]별 {y_plot} 비교 (상위 30개)",
            )
            fig_custom.update_traces(textposition="outside", cliponaxis=False)
            st.plotly_chart(fig_custom, use_container_width=True, key="frag_custom_chart")

    with v_tab3:
        korean_tables = build_korean_stat_tables(target_df, aux_sheets=aux_sheets, threshold=defect_threshold)
        for t_title, t_df in korean_tables.items():
            st.markdown(f"**■ {t_title}**")
            st.dataframe(style_dataframe_with_colors(t_df), use_container_width=True, hide_index=True)

def render_agent_analysis_section(target_df, raw_df, summary_df, selected_models, active_filter_text, aux_sheets, defect_threshold, pipeline_slot, rag_knowledge_text):
    st.info("분석 섹션")

def render_advanced_extensions_hub(target_df, raw_df, active_filter_text, aux_sheets, defect_threshold, rag_knowledge_text):
    st.info("확장 모듈 로드됨")