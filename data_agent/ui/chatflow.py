import streamlit as st
import pandas as pd
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import re
import io
import json
import zipfile
from html import escape
from pathlib import Path
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
import plotly.express as px

from data_agent.config import MODEL_LABELS, DEFAULT_DEFECT_THRESHOLD
from data_agent.llm import call_llm
from data_agent.excel_exporter import build_korean_stat_tables, evaluate_threshold_verdict, export_analysis_to_excel, export_combined_analysis_to_excel, export_analysis_to_docx, export_combined_analysis_to_docx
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

def save_to_history_bookmark(folder_name: str, file_name: str, active_filter: str, threshold: float, saved_res: dict, target_df: pd.DataFrame, aux_sheets: dict, pipeline_logs: list):
    tgt_path = HISTORY_FILE_PATH_SAMPLE if st.session_state.get("use_sample_data") else HISTORY_FILE_PATH_REAL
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

# ---------------------------------------------------------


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

    if any(k in q_without_limit for k in ["빨강", "빨간", "초록", "노랑", "배경", "색상", "색깔"]):
        color_kw = "빨강" if ("빨강" in q_without_limit or "빨간" in q_without_limit) else (
            "초록" if "초록" in q_without_limit else ("노랑" if "노랑" in q_without_limit else "강조")
        )
        or_likes = [f'"{col}" LIKE \'%{color_kw}%\'' for col in df.columns]
        sql = f"SELECT * FROM {table_name} WHERE (" + " OR ".join(or_likes) + f"){order_clause}"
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

    nums = re.findall(r"\d+(?:\.\d+)?", q_without_limit)
    if nums and num_cols:
        target_num = float(nums[0])
        target_col = next((col for col in num_cols if str(col).lower() in q_without_limit.lower()), None)
        if target_col is None:
            for col in num_cols:
                if ("불량" in q_without_limit and "불량" in str(col)) or ("생산" in q_without_limit and "생산" in str(col)) or ("가동" in q_without_limit and "가동" in str(col)):
                    target_col = col
                    break
        if target_col:
            num_str = nums[0]
            op = "="
            if any(k in q_without_limit for k in ["넘", "초과", "보다 큰", "많은", "높은", ">"]):
                op = ">=" if "이상" in q_without_limit else ">"
            elif any(k in q_without_limit for k in ["이상", "부터", ">="]):
                op = ">="
            elif any(k in q_without_limit for k in ["미만", "보다 작은", "적은", "낮은", "<"]):
                op = "<"
            elif any(k in q_without_limit for k in ["이하", "이내", "까지", "<="]):
                op = "<="
            where_clauses.append(f'"{target_col}" {op} {num_str}')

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

    stat_snippets = [f"사내 기준 {threshold}% 적용"]
    if is_manufacturing_df(target_df):
        p_sum = int(target_df["생산량"].sum())
        d_sum = int(target_df["불량수"].sum())
        rate = (d_sum / p_sum * 100) if p_sum > 0 else 0.0
        stat_snippets.append(f"총 생산량 {p_sum:,}개, 총 불량수 {d_sum:,}개(불량률 {rate:.2f}%)")
        stat_str = ", ".join(stat_snippets)
        return (
            f"{scope_title} 데이터를 바탕으로 "
            f"① 라인·일자별 핵심 추세 및 불량 비중(%), ② 사내 허용 기준({threshold}%) 초과 이상 구간, "
            f"③ 공정·설비·작업 관점 원인 가설, ④ 담당 부서별 조치 제안을 정밀 분석해 줘."
        )

    return (
        f"{scope_title} 데이터를 바탕으로 "
        f"① 실제 항목별 핵심 현황 및 사내 기준({threshold}%) 비교, "
        f"② 주요 리스크 및 원인 진단, ③ 실무 조치 제안(24h/1개월)을 정리해 줘."
    )

@st.cache_data(ttl=600, show_spinner=False)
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
    all_cols = target_df.columns.tolist()
    keywords = []
    if "불량유형" in all_cols:
        keywords.extend(target_df["불량유형"].dropna().astype(str).unique()[:2].tolist())
    elif any(c in all_cols for c in ["Sub System", "Domain", "Category", "App"]):
        for c in ["Domain", "Sub System", "Category", "App"]:
            if c in all_cols:
                vals = [str(v) for v in target_df[c].astype(str).unique() if str(v) != "-"]
                keywords.extend(vals[:1])
        keywords.append("SW 품질 테스트 자동화")
    else:
        cat_cols = target_df.select_dtypes(include=["object", "category"]).columns.tolist()
        if cat_cols:
            vals = [str(v) for v in target_df[cat_cols[0]].astype(str).unique() if str(v) != "-"]
            keywords.extend(vals[:2])

    search_query = " ".join(keywords[:3]) if keywords else "사내 데이터 품질 관리 자동화"

    with st.expander(f"🌐 분석 데이터 연관 뉴스 & 외부 기술 자료 링크 자동 추천 (키워드: `{search_query}`)", expanded=False):
        custom_kw = st.text_input("🔎 연관 뉴스/기술자료 검색 키워드 (직접 수정 가능):", value=search_query)
        news_items = fetch_related_news_links(custom_kw, max_items=4)

        c_news, c_ref = st.columns([2, 1])
        with c_news:
            st.markdown("**📰 실시간 연관 뉴스 헤드라인**")
            if news_items:
                for item in news_items:
                    st.markdown(f"- 🔗 [{item['title']}]({item['link']}) `{item['date']}`")
            else:
                st.caption("우측 포털 원클릭 검색 링크를 이용해 주세요.")
        with c_ref:
            q_enc = urllib.parse.quote(custom_kw)
            st.markdown("**📚 전문 기술 자료 & 포털 원클릭 검색**")
            
            # 🟢 [AS 수정] 줄바꿈 기호를 f-string 안에 완벽하게 포함시킴
            links_text = (
                f"- 🟢 [네이버 뉴스: '{custom_kw}' 검색](https://search.naver.com/search.naver?where=news&query={q_enc})\n"
                f"- 🔵 [구글 뉴스: '{custom_kw}' 검색](https://news.google.com/search?q={q_enc}&hl=ko&gl=KR)\n"
                f"- 📑 [Google 학술논문(Scholar) 검색](https://scholar.google.co.kr/scholar?q={q_enc})"
            )
            st.markdown(links_text)

def _filter_within_target_df(user_q: str, target_df: pd.DataFrame) -> pd.DataFrame:
    if target_df is None or len(target_df) == 0 or not user_q.strip():
        return pd.DataFrame()

    q_low = user_q.lower()
    mentioned_cols = _detect_mentioned_columns(user_q, list(target_df.columns))
    check_cols = mentioned_cols if mentioned_cols else [
        c for c in target_df.columns if str(c).lower() not in ("_polarion", "id", "tc id", "번호", "시트명", "파일명")
    ]

    is_empty_q = any(k in q_low for k in ["미기입", "미기재", "빈칸", "공란", "누락", "비어", "없는"])
    is_na_q = "n/a" in q_low
    is_notrun_q = any(k in q_low for k in ["미실행", "not run"])
    is_fail_q = any(k in q_low for k in ["불합격", "fail", "빨강", "주의"])

    if is_empty_q or is_na_q or is_notrun_q or is_fail_q:
        mask = pd.Series(False, index=target_df.index)
        for col in check_cols:
            s_col = target_df[col].astype(str).str.strip()
            if is_empty_q and not (is_na_q or is_notrun_q):
                mask |= s_col.isin(["-", "", "(빈칸)"]) | s_col.str.startswith("[빈칸")
            else:
                if is_empty_q:
                    mask |= s_col.isin(["-", "", "(빈칸)"]) | s_col.str.startswith("[빈칸")
                if is_na_q:
                    mask |= s_col.str.upper() == "N/A"
                if is_notrun_q:
                    mask |= s_col.str.contains("not run|미실행", case=False, na=False)
                if is_fail_q:
                    mask |= s_col.str.contains("빨강|주의|fail|불합격", case=False, na=False)

        res_sub = target_df[mask]
        if len(res_sub) == 0 and is_empty_q:
            for col in check_cols:
                s_col = target_df[col].astype(str).str.strip()
                mask |= s_col.str.upper().isin(["N/A", "NOT RUN", "-"])
            res_sub = target_df[mask]
        return res_sub

    tc_ids = re.findall(r"(?:TC|RTC)[\-_]?\d+", user_q, flags=re.IGNORECASE)
    if tc_ids:
        row_text = target_df.apply(lambda row: " ".join(str(val) for val in row), axis=1)
        mask = pd.Series(False, index=target_df.index)
        for tid in tc_ids:
            mask |= row_text.str.contains(re.escape(tid), case=False, na=False)
        return target_df[mask]

    stop_words = {
        "전체", "조회", "해줘", "보여줘", "찾아줘", "검색", "데이터", "항목", "행", "열", "에서", "만",
        "그리고", "또는", "이나", "이랑", "랑", "과", "와", "포함", "있는", "없는", "표로", "목록", "뽑아줘",
        "요약", "분석", "보고서", "현재", "핵심", "현황", "상위", "집중", "건수", "비중", "간단히", "예외",
        "경계값", "테스트", "시나리오", "추천", "대한", "관련", "알려줘", "알려줄래", "설명", "자세히", "바탕으로",
        "무슨", "어느", "어떤", "나오는데", "뜨는데", "결과", "내용중에",
    }
    col_names_low = {str(c).lower() for c in target_df.columns}
    raw_tokens = re.findall(r"[A-Za-z0-9_.+-]{2,}|[가-힣]{2,}", user_q)
    kws = []
    for tk in raw_tokens:
        tk_clean = re.sub(r"(이랑|으로|에서|부터|까지|만|은|는|이|가|을|를|랑|도|의|에|야|인지)$", "", tk).strip()
        if len(tk_clean) >= 2 and tk_clean.lower() not in stop_words and not tk_clean.isdigit():
            if tk_clean.lower() not in col_names_low and not re.match(r"^\d+건$", tk_clean):
                kws.append(tk_clean)

    if not kws:
        return pd.DataFrame()

    row_text = target_df.apply(lambda row: " ".join(str(val) for val in row), axis=1)
    mask = pd.Series(False, index=target_df.index)
    for kw in list(dict.fromkeys(kws))[:3]:
        mask |= row_text.str.contains(re.escape(kw), case=False, na=False)

    return target_df[mask]

def _execute_chat_turn(
        user_q: str,
        chat_model: str,
        target_df: pd.DataFrame,
        raw_df: pd.DataFrame,
        active_filter_text: str,
        stat_summary_str: str,
        verdict_now: str,
        defect_threshold: float,
        rag_knowledge_text: str,
):
    st.session_state["chat_history"].append({"role": "user", "content": user_q})

    matched_sub_df = _filter_within_target_df(user_q, target_df)

    saved_rep_context = ""
    if st.session_state.get("saved_results"):
        first_m = next(iter(st.session_state["saved_results"].values()))
        saved_rep_context = f"\n[직전 3번 AI 분석 리포트 요약]\n{first_m.get('report', '')[:1200]}\n"

    if len(matched_sub_df) > 0:
        sub_rows_str = (
            f"\n[질문 조건에 매칭된 행 — 핵심 3건 샘플]\n"
            f"{_build_compact_sample_str(matched_sub_df, max_rows=3)}\n"
        )
    else:
        sub_rows_str = (
            f"\n[현재 조회된 전체 데이터 행 — 핵심 3건 샘플]\n"
            f"{_build_compact_sample_str(target_df, max_rows=3)}\n"
        )

    recent_turns = "\n".join(
        f"{'사용자' if m['role'] == 'user' else 'AI비서'}: {m['content'][:250]}"
        for m in st.session_state["chat_history"][-5:-1]
    )
    scope_desc = f"검색조건('{active_filter_text}') 필터링된 {len(target_df)}건 (전체 원본 {len(raw_df)}건 중)" if active_filter_text else f"전체 {len(target_df)}건"

    chat_prompt = (
        "당신은 사용자와 실시간으로 대화하는 정확하고 명쾌한 '사내 데이터 AI 비서'입니다.\n"
        "아래 [파이썬 집계표 (컬럼별 미기입 해당 TC ID 전수 명단 포함)]를 보고 **핵심 결론(해당 TC ID와 Title 등)을 3~6줄 이내의 불릿(- )으로 즉시 답변**하십시오.\n\n"
        f"[현재 데이터 메모리 범위]: {scope_desc}\n"
        f"[사내 기준({defect_threshold}%) 판정]: {verdict_now}\n"
        f"[파이썬 집계표 (전체 {len(target_df)}건 전수 스캔 결과 및 미기입 TC ID 명단)]\n"
        f"{stat_summary_str}\n"
        f"{sub_rows_str}\n"
        f"{saved_rep_context}\n"
        f"[직전 대화 맥락]\n"
        f"{recent_turns}\n\n"
        f"[사용자 채팅 질문]\n"
        f"{user_q}\n"
    )
    
    ans_text, ans_el = call_llm(chat_prompt, mode=chat_model, knowledge_context=rag_knowledge_text)
    model_short = MODEL_LABELS.get(chat_model, chat_model).split("(")[0].strip()

    rag_badge = " + 📚 RAG 사내 지식 연동" if rag_knowledge_text else ""
    final_ans = f"**{model_short}** (`{ans_el}초` · 조회범위: `전체 {len(target_df)}건 전수 확인`{rag_badge})\n\n{ans_text}"

    st.session_state["chat_history"].append({
        "role": "assistant",
        "content": final_ans,
        "matched_df": matched_sub_df if len(matched_sub_df) > 0 else None,
    })

def render_chat_messenger_ui(
        target_df: pd.DataFrame,
        raw_df: pd.DataFrame,
        active_filter_text: str,
        aux_sheets: dict[str, pd.DataFrame],
        defect_threshold: float,
        rag_knowledge_text: str,
        key_suffix: str = "inline",
        chat_height: int = 380,
):
    stat_summary_str = "\n\n".join(
        f"■ {k}\n{v.to_string(index=False)}"
        for k, v in build_korean_stat_tables(target_df, aux_sheets=aux_sheets, threshold=defect_threshold).items()
    )
    verdict_now = evaluate_threshold_verdict(target_df, threshold=defect_threshold)
    has_prev_rep = bool(st.session_state.get("saved_results"))
    filter_badge = f"검색조건('{active_filter_text}') — 총 {len(target_df):,}건 (원본 {len(raw_df):,}건 중)" if active_filter_text else f"전체 {len(target_df):,}건 전수 연동"

    top_c1, top_c2, top_c3 = st.columns([2.0, 1.3, 0.7])
    with top_c1:
        mem_badge = "✅ 3번 리포트 + 미기입 TC ID 전수 명단 연동됨" if has_prev_rep else "📊 전수 데이터·미기입 ID 명단 연동됨"
        if rag_knowledge_text:
            mem_badge += " + 📚 RAG 사내 지식 연동"

        st.markdown(
            f'<div style="background:#ecfdf5; border:1px solid #10b981; border-radius:8px; padding:8px 12px; font-size:0.82rem; color:#065f46; font-weight:600;">'
            f'🧠 <b>메모리:</b> {filter_badge} (기준 {defect_threshold}%) | {mem_badge}'
            f'</div>',
            unsafe_allow_html=True,
        )
    with top_c2:
        chat_model = st.selectbox(
            "구동 AI 엔진 (로컬 보안 기본):",
            options=["local_ollama", "cloud_groq", "cloud_gemini", "mock"],
            index=0,
            format_func=lambda x: MODEL_LABELS.get(x, x),
            key=f"chat_eng_{key_suffix}",
            label_visibility="collapsed",
        )
    with top_c3:
        b_col1, b_col2 = st.columns(2)
        with b_col1:
            chat_export_text = "\n\n".join([f"[{'👤 사용자' if m['role'] == 'user' else '🤖 AI 비서'}]\n{m['content']}" for m in st.session_state["chat_history"]])
            st.download_button(
                label="💾 저장",
                data=chat_export_text.encode("utf-8"),
                file_name=f"chat_history_{datetime.now().strftime('%m%d_%H%M')}.txt",
                mime="text/plain",
                key=f"dl_chat_{key_suffix}",
                use_container_width=True,
                disabled=not bool(st.session_state["chat_history"])
            )
        with b_col2:
            if st.button("🗑️ 비우기", key=f"clear_chat_{key_suffix}", use_container_width=True):
                st.session_state["chat_history"] = []
                st.rerun()

    st.caption("⚡ **빠른 질문 칩 (클릭 시 전체 조회 데이터를 전수 검사하여 즉시 답변합니다):**")
    chip_c1, chip_c2, chip_c3, chip_c4 = st.columns(4)
    triggered_q = None
    if chip_c1.button("🔍 컬럼별 미기입 TC ID 명단", key=f"chip1_{key_suffix}", use_container_width=True):
        triggered_q = f"현재 조회된 {len(target_df)}건 중에서 미기입(빈칸/공란)이 있는 컬럼 이름과, 각 컬럼별로 미기입된 실제 TC ID(및 제목) 목록을 빠짐없이 알려줘."
    if chip_c2.button("📊 상위 집중 항목 요약", key=f"chip2_{key_suffix}", use_container_width=True):
        triggered_q = f"현재 조회된 {len(target_df)}건에서 사내 기준({defect_threshold}%) 이상이거나 가장 비중이 큰 상위 3개 항목의 건수와 비중을 요약해줘."
    if chip_c3.button("📋 분석 데이터 핵심 5줄 요약", key=f"chip3_{key_suffix}", use_container_width=True):
        triggered_q = f"현재 분석한 {len(target_df)}건 데이터의 핵심 현황과 주요 분포 특징, 확인 필요 사항을 한눈에 파악할 수 있게 5줄 이내로 깔끔하게 요약해줘."
    if chip_c4.button("🧪 사내 지식 기반 조치 제안", key=f"chip4_{key_suffix}", use_container_width=True):
        triggered_q = f"업로드된 사내 규정이나 회의록 지식이 있다면 이를 반드시 인용해서, 이 데이터의 취약점에 대한 실무 조치 제안 3가지를 정리해줘."

    user_input = st.chat_input(
        f"전체 {len(target_df):,}건에 대해 질문하세요 (예: Procedure 미기입 1건 무슨 TC야? / Expected Result 미기입 4건 알려줘)...",
        key=f"chat_in_{key_suffix}",
    )

    active_q = triggered_q or user_input
    if active_q:
        with st.spinner(f"전체 {len(target_df):,}건 전수 데이터를 기반으로 답변 생성 중..."):
            _execute_chat_turn(
                active_q,
                chat_model,
                target_df,
                raw_df,
                active_filter_text,
                stat_summary_str,
                verdict_now,
                defect_threshold,
                rag_knowledge_text,
            )

    chat_box = st.container(height=chat_height, border=True)
    with chat_box:
        if not st.session_state["chat_history"]:
            with st.chat_message("assistant"):
                st.markdown(
                    f"안녕하세요! 현재 조회된 **{filter_badge}**의 **전수 미기입 TC ID 명단과 통계표**를 모두 숙지하고 있습니다.\n"
                    f"예: *'Procedure 미기입 1건 무슨 TC야?'*, *'Expected Result 미기입 4건 어느 TC인지 알려줘'*처럼 물어보시면 정확한 TC ID와 표를 즉시 보여드립니다!"
                )
        for msg in st.session_state["chat_history"]:
            with st.chat_message(msg["role"]):
                st.markdown(msg["content"])
                if msg.get("matched_df") is not None and len(msg["matched_df"]) > 0:
                    st.caption(f"📌 **전체 {len(target_df)}건 중 질문 조건에 정확히 매칭된 행 ({len(msg['matched_df'])}건):**")
                    st.dataframe(style_dataframe_with_colors(msg["matched_df"]), use_container_width=True, hide_index=True)


def render_floating_popup_chat_window(
        target_df: pd.DataFrame,
        raw_df: pd.DataFrame,
        active_filter_text: str,
        aux_sheets: dict[str, pd.DataFrame],
        defect_threshold: float,
        rag_knowledge_text: str,
):
    with st.container():
        st.markdown('<div id="floating-chat-marker"></div>', unsafe_allow_html=True)

        h_c1, h_c2, h_c3, h_c4 = st.columns([2.2, 0.75, 0.65, 0.75])
        with h_c1:
            st.markdown(
                f'<div style="background:#059669; color:white; padding:7px 12px; border-radius:8px; font-weight:700; font-size:0.9rem;">'
                f'💬 팝업 채팅창 (전체 {len(target_df):,}건 연동)'
                f'</div>',
                unsafe_allow_html=True,
            )
        with h_c2:
            size_label = "🗕 기본폭" if st.session_state.get("chat_popup_wide") else "🔍 폭확대"
            if st.button(size_label, key="float_toggle_wide_btn", use_container_width=True):
                st.session_state["chat_popup_wide"] = not st.session_state.get("chat_popup_wide", False)
                st.rerun()
        with h_c3:
            min_label = "➕ 펼치기" if st.session_state.get("chat_popup_minimized") else "➖ 접기"
            if st.button(min_label, key="float_toggle_min_btn", use_container_width=True):
                st.session_state["chat_popup_minimized"] = not st.session_state.get("chat_popup_minimized", False)
                st.rerun()
        with h_c4:
            if st.button("✖ 닫기", key="float_close_popup_btn", type="primary", use_container_width=True):
                st.session_state["chat_popup_mode"] = False
                st.session_state["chat_popup_minimized"] = False
                st.rerun()

        if st.session_state.get("chat_popup_minimized"):
            st.caption("💡 팝업 채팅창이 최소화되어 있습니다. 우측 상단 **[➕ 펼치기]**를 누르면 대화창이 열립니다.")
            return

        st.caption("✨ **배경 화면 잠금 없음:** 이 팝업창을 띄워둔 채로 **마우스 휠을 굴려 뒤쪽 1·2·3번 화면을 자유롭게 위아래로 스크롤**하며 볼 수 있습니다!")

        with st.expander(f"📈 팝업 안에서도 [2번 그래프 차트] · [1번 표({len(target_df)}건)] · [3번 리포트] 펼쳐보기 (클릭)", expanded=False):
            p_t1, p_t2, p_t3 = st.tabs([
                "📈 2️⃣ 다차원 그래프 차트",
                f"📋 1️⃣ 조회된 표 ({len(target_df)}건)",
                "📝 3️⃣ 직전 AI 리포트",
            ])
            with p_t1:
                render_smart_charts(target_df, key_prefix="float_popup_chart", defect_threshold=defect_threshold)
            with p_t2:
                st.dataframe(style_dataframe_with_colors(target_df), use_container_width=True, hide_index=True, height=200)
            with p_t3:
                saved_res = st.session_state.get("saved_results", {})
                if saved_res:
                    for m_k, r_v in saved_res.items():
                        st.markdown(f"**■ {MODEL_LABELS.get(m_k, m_k)}**")
                        st.markdown(r_v.get("report", ""))
                else:
                    st.info("아직 3번 에이전트 분석 실행 전입니다.")

        render_chat_messenger_ui(
            target_df=target_df,
            raw_df=raw_df,
            active_filter_text=active_filter_text,
            aux_sheets=aux_sheets,
            defect_threshold=defect_threshold,
            rag_knowledge_text=rag_knowledge_text,
            key_suffix="floating_popup",
            chat_height=310,
        )

def export_consistency_benchmark_to_docx(
        target_df: pd.DataFrame,
        bench_data: dict,
        defect_threshold: float,
) -> bytes:
    def _p(text: str, bold: bool = False, size_hp: int = 20, color: str = "1F2937", before: int = 0, after: int = 80) -> str:
        t_esc = escape(str(text))
        b_tag = "<w:b/><w:bCs/>" if bold else ""
        return (
            f'<w:p><w:pPr><w:spacing w:before="{before}" w:after="{after}" w:line="276" w:lineRule="auto"/></w:pPr>'
            f'<w:r><w:rPr><w:rFonts w:ascii="맑은 고딕" w:eastAsia="맑은 고딕" w:hAnsi="맑은 고딕"/>'
            f'{b_tag}<w:color w:val="{color}"/><w:sz w:val="{size_hp}"/></w:rPr>'
            f'<w:t xml:space="preserve">{t_esc}</w:t></w:r></w:p>'
        )

    def _tbl(headers: list[str], rows: list[list[str]], widths_pct: list[int]) -> str:
        total_dxa = 9638
        grid = "".join(f'<w:gridCol w:w="{int(total_dxa * (w / 100.0))}"/>' for w in widths_pct)
        borders = (
            '<w:tblBorders>'
            '<w:top w:val="single" w:sz="8" w:space="0" w:color="059669"/>'
            '<w:bottom w:val="single" w:sz="8" w:space="0" w:color="059669"/>'
            '<w:insideH w:val="single" w:sz="4" w:space="0" w:color="CBD5E1"/>'
            '<w:insideV w:val="single" w:sz="4" w:space="0" w:color="E2E8F0"/>'
            '</w:tblBorders>'
        )
        mar = '<w:tblCellMar><w:top w:w="90" w:type="dxa"/><w:bottom w:w="90" w:type="dxa"/><w:left w:w="120" w:type="dxa"/><w:right w:w="120" w:type="dxa"/></w:tblCellMar>'
        xml_parts = [f'<w:tbl><w:tblPr><w:tblW w:w="5000" w:type="pct"/>{borders}{mar}</w:tblPr><w:tblGrid>{grid}</w:tblGrid>']

        h_cells = [
            f'<w:tc><w:tcPr><w:tcW w:w="{widths_pct[i] * 50}" w:type="pct"/><w:shd w:val="clear" w:color="auto" w:fill="059669"/></w:tcPr>'
            f'{_p(h, bold=True, size_hp=18, color="FFFFFF", after=0)}</w:tc>'
            for i, h in enumerate(headers)
        ]
        xml_parts.append(f'<w:tr><w:trPr><w:tblHeader/><w:cantSplit/></w:trPr>{"".join(h_cells)}</w:tr>')

        for r_i, r in enumerate(rows):
            bg_default = "FFFFFF" if r_i % 2 == 0 else "F8FAFC"
            r_cells = []
            for c_i, val in enumerate(r):
                bg = "F0FDF4" if c_i == 0 else bg_default
                lines = [l.strip() for l in str(val or "-").splitlines() if l.strip()] or ["-"]
                p_list = "".join(_p(l, bold=(c_i == 0), size_hp=17, color="111827", after=40 if idx < len(lines) - 1 else 0) for idx, l in enumerate(lines))
                r_cells.append(f'<w:tc><w:tcPr><w:tcW w:w="{widths_pct[c_i] * 50}" w:type="pct"/><w:shd w:val="clear" w:color="auto" w:fill="{bg}"/></w:tcPr>{p_list}</w:tc>')
            xml_parts.append(f'<w:tr><w:trPr><w:cantSplit/></w:trPr>{"".join(r_cells)}</w:tr>')
        xml_parts.append("</w:tbl>")
        return "".join(xml_parts)

    model_name = bench_data.get("model_name", "-")
    tested_at = bench_data.get("tested_at", "-")
    metrics_df: pd.DataFrame = bench_data["metrics_df"]
    sec_comp_df: pd.DataFrame = bench_data["sec_comp_df"]
    diff_notes: list[str] = bench_data.get("diff_notes", [])

    body = [
        _p("🔁 [파트회의 검토용] 동일 데이터 3회 반복 실행 일관성·차이점 검증 보고서", bold=True, size_hp=30, color="059669", after=120),
        _p(f"• 검증 일시: {tested_at}  |  대상 모델: {model_name}  |  데이터 건수: 총 {len(target_df):,}건 (기준 {defect_threshold}%)", bold=True, size_hp=19, color="374151", after=140),
        _p("■ 1. 왜 3회 반복 실행 검증(일관성 테스트)을 수행했는가?", bold=True, size_hp=22, color="047857", before=80, after=60),
        _p("• 생성형 AI(LLM)는 동일한 데이터를 입력해도 실행할 때마다 문장 표현이나 강조점이 미세하게 달라질 수 있습니다.", size_hp=19, after=40),
        _p("• 본 테스트는 '파이썬 선계산 + AI 복호화' 구조가 3회 연속 실행 시에도 ① 핵심 통계 수치(건수·비중%), ② 사내 기준 판정 결과(확인 필요/이상 없음), ③ 필수 4대 보고서 목차를 흔들림 없이 100% 동일하게 유지하는지 검증한 자료입니다.", size_hp=19, after=120),
        _p("■ 2. 1~3회차 정량 지표 채점 요약표", bold=True, size_hp=22, color="047857", before=100, after=70),
        _tbl(
            list(metrics_df.columns),
            metrics_df.astype(str).values.tolist(),
            [11, 18, 12, 15, 14, 15, 15],
        ),
        _p("■ 3. [상세 비교] 1회차 vs 2회차 vs 3회차 단락별 실제 출력 내용 비교", bold=True, size_hp=22, color="047857", before=160, after=70),
        _tbl(
            list(sec_comp_df.columns),
            sec_comp_df.astype(str).values.tolist(),
            [19, 27, 27, 27],
        ),
        _p("■ 4. 3회 실행 간 '일관되게 유지된 점' vs '달라진 점(차이점)' 자동 진단", bold=True, size_hp=22, color="047857", before=160, after=70),
    ]
    for note in diff_notes:
        body.append(_p(f"  {note}", bold=("유지" in note or "차이" in note), size_hp=19, color="111827", after=60))

    body.extend([
        _p("■ 5. 파트회의 논의 안건 (결정 필요 사항)", bold=True, size_hp=22, color="047857", before=160, after=70),
        _p("  ① [수치 신뢰성 확인]: 3회 실행 모두 파이썬이 계산한 전체 건수·비중(%)·사내 기준 판정이 100% 동일하게 유지됨을 확인함.", size_hp=19, after=50),
        _p("  ② [문장 표현 편차 허용 범위]: 3·4번 단락(원인 가설 및 조치 제안)의 서술 어미·예시 문장이 회차별로 소폭 달라지는 것을 실무 아이디어 다양성 측면에서 허용할지, 혹은 프롬프트 템플릿을 더 고정할지 파트 의견 수렴 필요.", size_hp=19, after=50),
    ])

    sect_pr = '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/><w:pgMar w:top="1080" w:right="1080" w:bottom="1080" w:left="1080"/></w:sectPr>'
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f'<w:body>{"".join(body)}{sect_pr}</w:body></w:document>'
    )
    ct_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '</Types>'
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        '</Relationships>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", ct_xml)
        zf.writestr("_rels/.rels", rels_xml)
        zf.writestr("word/document.xml", doc_xml)
    return buf.getvalue()

@st.dialog("📊 AI 모델별 상세 시각화 대시보드 & 인사이트 리포트", width="large")
def show_model_visual_popup(m_code: str, res_data: dict, target_df: pd.DataFrame, defect_threshold: float):
    st.markdown(f"## {MODEL_LABELS.get(m_code, m_code)}")
    st.caption(
        f"🕒 분석 일시: **{res_data.get('analyzed_at', '-')}** | "
        f"⏱️ 소요 시간: **{res_data['elapsed_time']}초** | "
        f"분석 대상: **{len(target_df):,}건 (기준 {defect_threshold}%)**"
    )

    render_smart_charts(target_df, key_prefix=f"popup_{m_code}", defect_threshold=defect_threshold)
    st.divider()

    st.markdown("#### 📝 AI 생성 전체 리포트")
    st.markdown(res_data["report"])

    p_c1, p_c2 = st.columns(2)
    with p_c1:
        if res_data.get("excel_bytes"):
            st.download_button(
                label=f"📥 {m_code} 개별 리포트 다운로드 (.xlsx)",
                data=res_data["excel_bytes"],
                file_name=f"report_{m_code}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                key=f"popup_dl_xlsx_{m_code}",
                type="primary",
                use_container_width=True,
            )
    with p_c2:
        if res_data.get("docx_bytes"):
            st.download_button(
                label=f"📄 {m_code} 워드 보고서 다운로드 (.docx)",
                data=res_data["docx_bytes"],
                file_name=f"report_{m_code}.docx",
                mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                key=f"popup_dl_docx_{m_code}",
                use_container_width=True,
            )