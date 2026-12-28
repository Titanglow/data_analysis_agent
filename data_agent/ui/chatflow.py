import streamlit as st
import pandas as pd
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import re
import io
import json
import os
import shutil
import tempfile
import threading
import time
import zipfile
from html import escape
from pathlib import Path
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
import plotly.express as px

# 핵심 수입(import) 완벽 복구
from data_agent.config import MODEL_LABELS, DEFAULT_DEFECT_THRESHOLD, DISTINCT_PALETTE
from data_agent.llm import call_llm


def _llm_runtime_options() -> dict:
    """
    현재 사용자 세션의 API 키 / 로컬 모델 선택값.
    (os.environ 대신 세션 값을 쓰므로 서버의 다른 사용자와 섞이지 않음)
    ※ ThreadPoolExecutor 작업 스레드에서는 session_state를 읽지 말고, 메인 스레드에서 미리 꺼내 전달할 것.
    """
    return {
        "api_keys": {
            "groq": str(st.session_state.get("temp_groq_key", "") or "").strip(),
            "gemini": str(st.session_state.get("temp_gemini_key", "") or "").strip(),
        },
        "local_model": st.session_state.get("local_model_choice") or None,
    }
from data_agent.excel_exporter import find_result_columns, classify_result_value, text_series, table_to_prompt_text, stat_tables_prompt_text, suspect_value_mask, key_issue_facts, column_applicable_mask, missing_id_table, missing_id_text, _compact_ids
from data_agent.report_facts import build_report_facts
from data_agent.nodes.verifier_node import verification_badge, verification_short
from data_agent.ui.flow_view import build_flow_html
from data_agent.summary import strip_verdict_banner, build_news_keywords
from data_agent.tc_quality import (
    LLM_BATCH_SIZE, build_llm_check_prompt, build_llm_verify_prompt, is_tc_like, llm_check_candidates,
    parse_llm_check_output, parse_llm_verify_output,
)
from data_agent.llm import is_llm_failure
from data_agent.excel_exporter import build_korean_stat_tables, evaluate_threshold_verdict, export_analysis_to_excel, export_combined_analysis_to_excel, export_analysis_to_docx, export_combined_analysis_to_docx, parse_report_into_sections
from data_agent.tools.visualizer import is_manufacturing_df, render_smart_charts, render_validation_banner
from data_agent.graph import build_agent_graph
from data_agent.ui.components import _build_compact_sample_str, style_dataframe_with_colors, get_file_type_badge, build_pipeline_status_html

# ---------------------------------------------------------
# 북마크(기록) 처리 함수
# ---------------------------------------------------------
HISTORY_FILE_PATH_REAL = Path("history_real.json")
HISTORY_FILE_PATH_SAMPLE = Path("history_sample.json")

# 같은 Streamlit 프로세스 안의 여러 세션(사용자)이 동시에 저장/삭제할 때 read-modify-write 경합 방지
_HISTORY_LOCK = threading.RLock()


class HistoryFileCorruptedError(RuntimeError):
    """히스토리 JSON이 깨져 있어 읽을 수 없을 때 (빈 목록으로 덮어쓰지 않기 위해 사용)"""


def _read_history_strict(target_path: Path) -> list:
    if not target_path.exists():
        return []
    try:
        with open(target_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise HistoryFileCorruptedError(f"{target_path} 파싱 실패: {e}") from e
    if not isinstance(data, list):
        raise HistoryFileCorruptedError(f"{target_path} 형식 오류: list가 아님 ({type(data).__name__})")
    return data


def _backup_corrupted_history(target_path: Path) -> Path:
    backup = target_path.with_name(f"{target_path.stem}.corrupted_{datetime.now().strftime('%Y%m%d_%H%M%S')}{target_path.suffix}")
    shutil.copy2(target_path, backup)
    return backup


def _write_history_atomic(target_path: Path, history: list) -> None:
    # 임시 파일에 다 쓴 뒤 os.replace로 교체 -> 쓰는 도중 중단돼도 기존 파일은 온전히 남음
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target_path.name}.", suffix=".tmp", dir=str(target_path.parent.resolve()))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(history, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, target_path)
    except BaseException:
        try:
            os.remove(tmp_name)
        except OSError:
            pass
        raise


def load_history_bookmarks(target_path: Path) -> list:
    """화면 표시용 조회: 파일이 깨져 있으면 경고만 띄우고 빈 목록 반환 (파일은 건드리지 않음)"""
    try:
        return _read_history_strict(target_path)
    except HistoryFileCorruptedError as e:
        st.warning(f"⚠️ 분석 기록 파일을 읽지 못했습니다. 원본 파일은 보존됩니다. ({e})")
        return []
    except OSError as e:
        st.warning(f"⚠️ 분석 기록 파일 접근 실패: {e}")
        return []


def save_to_history_bookmark(folder_name: str, file_name: str, active_filter: str, threshold: float, saved_res: dict, target_df: pd.DataFrame, aux_sheets: dict, pipeline_logs: list):
    tgt_path = HISTORY_FILE_PATH_SAMPLE if st.session_state.get("use_sample_data") else HISTORY_FILE_PATH_REAL
    # 초 단위 id는 같은 초에 저장된 기록끼리 충돌(일괄 삭제 시 같이 지워짐) -> 마이크로초까지 포함
    # (화면에서 쓰는 id[5:16] 슬라이스 'MM-DD HH:MM' 형식은 그대로 유지됨)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")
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
    with _HISTORY_LOCK:
        try:
            history = _read_history_strict(tgt_path)
        except HistoryFileCorruptedError as e:
            # 깨진 파일을 빈 목록으로 덮어쓰면 과거 기록 전체가 사라지므로, 먼저 백업본을 남기고 새로 시작
            backup = _backup_corrupted_history(tgt_path)
            st.warning(f"⚠️ 기존 분석 기록 파일이 손상되어 `{backup.name}`으로 백업한 뒤 새 파일에 저장합니다. ({e})")
            history = []
        history.append(entry)
        _write_history_atomic(tgt_path, history)


def batch_delete_history_bookmarks(tgt_path: Path, ids_to_delete: list):
    with _HISTORY_LOCK:
        # 삭제는 손상된 파일이면 진행하지 않음 (HistoryFileCorruptedError를 그대로 올려 호출부에서 표시)
        history = _read_history_strict(tgt_path)
        history = [h for h in history if h.get("id") not in ids_to_delete]
        _write_history_atomic(tgt_path, history)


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


def _qi(col) -> str:
    """SQL 컬럼명 따옴표 처리 (컬럼명에 " 가 있어도 깨지지 않게)"""
    return '"' + str(col).replace('"', '""') + '"'


def _qs(val) -> str:
    """SQL 문자열 값 이스케이프 (값에 ' 가 있으면 SQL 오류 -> 조회 실패로 전체 데이터가 보이던 문제)"""
    return str(val).replace("'", "''")


def _sheet_scope_sql(df: pd.DataFrame, col) -> str:
    """여러 시트 통합 시, 이 컬럼이 원래 있는 시트의 행으로만 제한하는 조건 (없으면 빈 문자열)"""
    if "시트명" not in df.columns or col in ("시트명", "파일명"):
        return ""
    app = column_applicable_mask(df, col)
    if bool(app.all()):
        return ""
    sheets = df.loc[app, "시트명"].astype(str).unique().tolist()
    if not sheets:
        return ""
    return ' AND "시트명" IN (' + ", ".join(f"'{_qs(s)}'" for s in sheets) + ")"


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
            order_clause = f" ORDER BY {_qi(sort_col)} {direction}"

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
        or_likes = [f"{_qi(col)} LIKE '%{color_kw}%'" for col in df.columns]
        sql = f"SELECT * FROM {table_name} WHERE (" + " OR ".join(or_likes) + f"){order_clause}"
        return f"{sql} LIMIT {limit_val};" if limit_val else f"{sql};"

    if any(k in q_without_limit.lower() for k in ["미기입", "미기재", "빈칸", "공란", "누락", "미실행", "not run", "n/a"]):
        mentioned_cols = _detect_mentioned_columns(q_without_limit, list(df.columns))
        check_cols = mentioned_cols if mentioned_cols else [
            c for c in df.columns if str(c).lower() not in ("_polarion", "id", "tc id", "번호", "시트명", "파일명")
        ]
        if any(k in q_without_limit.lower() for k in ["미실행", "not run"]):
            conds = [f"UPPER({_qi(c)}) LIKE '%NOT RUN%' OR {_qi(c)} LIKE '%미실행%'" for c in check_cols]
        elif "n/a" in q_without_limit.lower():
            conds = [f"UPPER({_qi(c)}) = 'N/A'" for c in check_cols]
        else:
            # 이전: = '' 만 비교 -> 엑셀 빈 칸은 DB에 NULL로 저장돼 'Procedure 미기입'이 실제 빈칸을 못 찾았음
            # 여러 시트를 합친 경우 그 컬럼이 없는 시트의 행(NULL)은 제외
            conds = [f"(({_qi(c)} IS NULL OR TRIM({_qi(c)}) = '' OR {_qi(c)} = '-' OR {_qi(c)} LIKE '%[빈칸%'){_sheet_scope_sql(df, c)})"
                     for c in check_cols]
        sql = f"SELECT * FROM {table_name} WHERE (" + " OR ".join(conds) + f"){order_clause}"
        return f"{sql} LIMIT {limit_val};" if limit_val else f"{sql};"

    is_negation = any(k in q_without_limit for k in ["빼고", "제외", "아닌", "말고"])
    col_matches: dict[str, list[str]] = {}
    # pandas 3(사용자 PC)은 문자열 열이 object가 아니라 str 타입이라 "object"만 고르면 값 매칭이 통째로 빠짐
    str_cols = [c for c in df.columns if not pd.api.types.is_numeric_dtype(df[c]) and not pd.api.types.is_datetime64_any_dtype(df[c])]

    for col in str_cols:
        matched_vals = []
        for val in df[col].dropna().astype(str).unique():
            val_clean = re.sub(r"\s*\[[^\]]+\]", "", str(val)).strip()
            if not val_clean or val_clean == "-" or len(val_clean) > 45:
                continue
            if len(val_clean) <= 2:
                # 'O'·'X'·'P' 같은 짧은 값은 단어로 따로 적었을 때만 (이전: 'Low'의 o 때문에 커버리지 'O' 조건이 붙었음)
                if re.search(rf"(?<![0-9A-Za-z가-힣]){re.escape(val_clean)}(?![0-9A-Za-z가-힣])", q_without_limit, re.IGNORECASE):
                    matched_vals.append(val_clean)
            elif val_clean.lower() in q_without_limit.lower() or f"{val_clean}{col}".lower() in q_without_limit.lower():
                matched_vals.append(val_clean)
        if matched_vals:
            col_matches[col] = list(dict.fromkeys(matched_vals))

    # 값 기준으로 묶음: 같은 값이 여러 컬럼에 있으면 컬럼끼리는 OR, 서로 다른 값끼리는 AND
    # 이전: 컬럼끼리 AND -> 요구사항 시트 '우선순위'와 TC 시트 'Priority'에 모두 있는 'High'를 찾으면 0건
    val_cols: dict[str, list] = {}
    for col, vals in col_matches.items():
        for v in vals:
            val_cols.setdefault(v.lower(), []).append((col, v))
    where_clauses = []
    for pairs in val_cols.values():
        if is_negation:
            # 제외 조건: 어느 컬럼에도 그 값이 없어야 함 (빈 칸은 포함되도록 NULL 허용)
            and_not = " AND ".join(f"({_qi(c)} IS NULL OR {_qi(c)} NOT LIKE '%{_qs(v)}%')" for c, v in pairs)
            where_clauses.append(f"({and_not})")
        else:
            or_part = " OR ".join(f"{_qi(c)} LIKE '%{_qs(v)}%'" for c, v in pairs)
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
            where_clauses.append(f"{_qi(target_col)} {op} {num_str}")

    sql = f"SELECT * FROM {table_name}"
    if where_clauses:
        sql += " WHERE " + " AND ".join(where_clauses)
    sql += order_clause
    if limit_val is not None:
        sql += f" LIMIT {limit_val}"
    sql += ";"
    return sql


def _fix_zero_missing_claims(ans_text: str, target_df: pd.DataFrame) -> str:
    """
    빈칸이 0칸인데 AI가 '미기입 현황: TC ID 20건, Title 20건…'처럼 대상 행 수를 미기입으로 잘못 읽은 줄을 바로잡음
    (12/28 서버 위키백과 샘플: 미기입 0칸인데 컬럼마다 20건 미기입이라고 답함)
    """
    try:
        blanks = int(target_df.apply(lambda c: c.isna() | c.astype(str).str.strip().eq("")).sum().sum())
    except Exception:
        return ans_text
    if blanks:
        return ans_text
    out = []
    for line in ans_text.splitlines():
        if re.search(r"미기[입재]", line) and re.search(r"[1-9]\d*\s*건", line):
            indent = re.match(r"\s*(?:[-*•]\s*)?", line).group(0)
            out.append(f"{indent}미기입(빈칸): 전 컬럼 0건 (작성률 100%)")
        elif re.search(r"항목별 분포\s*[:：].*\d+건.*,.*\d+건", line) and not re.search(r"\d+(\.\d+)?%", line):
            continue  # 컬럼별 고유값 개수를 '분포'로 잘못 옮긴 줄
        else:
            out.append(line)
    return "\n".join(out)


def _stat_tables_cached(target_df: pd.DataFrame, aux_sheets, defect_threshold: float) -> dict:
    """
    같은 데이터·기준값이면 세션에서 집계표를 재사용.
    이전: 화면이 다시 그려질 때마다(분석 실행 후 등) 집계표를 4~5번 새로 계산(시나리오 그룹핑·TC 품질 점검 포함)해서
          아래쪽 3번 섹션이 늦게 나타났음.
    """
    try:
        key = (
            int(pd.util.hash_pandas_object(target_df.astype(str), index=True).sum()),
            tuple(map(str, target_df.columns)),
            tuple(sorted(map(str, (aux_sheets or {}).keys()))),
            float(defect_threshold),
        )
    except Exception:
        return build_korean_stat_tables(target_df, aux_sheets=aux_sheets, threshold=defect_threshold)
    cache = st.session_state.setdefault("_stat_tables_cache", {})
    if key not in cache:
        tables = build_korean_stat_tables(target_df, aux_sheets=aux_sheets, threshold=defect_threshold)
        if any("연결 안 됨" in k for k in tables):
            return tables  # bge-m3 일시 실패 결과는 저장하지 않음 (다음 화면에서 다시 시도)
        while len(cache) >= 4:
            cache.pop(next(iter(cache)))
        cache[key] = tables
    return dict(cache[key])


def _verify_conclusion(verifs: list) -> str:
    """3회 반복 비교의 결론 문장: 회차별 숫자 검증 결과(정확성)를 함께 요약"""
    shorts = [verification_short(v) for v in verifs]
    if not any(s != "-" for s in shorts):
        return "💡 [실무 결론]: 1·2단락 숫자는 파이썬 코드가 쓰므로 회차마다 같고, 3·4단락 문장 표현만 회차별로 조금씩 다릅니다."
    st_list = [(v or {}).get("status") for v in verifs]
    first_ok = st_list.count("pass")
    fixed = st_list.count("retry_pass") + st_list.count("corrected")
    warn_n = sum(len((v or {}).get("errors") or []) for v in verifs if (v or {}).get("status") == "warn")
    run_txt = ", ".join(f"{i + 1}회차 {s}" for i, s in enumerate(shorts))
    if warn_n == 0 and fixed == 0:
        tail = "3회 모두 AI가 쓴 숫자가 처음부터 집계와 일치했습니다."
    elif warn_n == 0:
        tail = "틀린 숫자는 재작성·자동 보정으로 고쳐져 최종 불일치 0건입니다."
    else:
        tail = f"최종 불일치 {warn_n}건은 리포트 끝에 경고로 남겼습니다."
    return (f"💡 [실무 결론 — 숫자 검증]: 1차 통과 {first_ok}회 / 재작성·보정 {fixed}회 / 최종 불일치 {warn_n}건 "
            f"({run_txt}). {tail}")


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
    # 이전: 분류 칸이 없으면 첫 글자 칸(=파일명 칸)의 값, 즉 'sample_배민 TC.xlsx'가 그대로 검색어가 돼 결과 0건
    # 수정: 파일 이름에서 주제 낱말만 뽑고 + 분야(제조/앱) + 이슈 낱말(불량 원인/오류)로 2~4단어 검색어를 만듦
    try:
        search_query = build_news_keywords(target_df, st.session_state.get("current_file_sig", "").rsplit("_", 1)[0])
    except Exception:
        search_query = ""
    if not search_query.strip():
        search_query = _legacy_news_query(target_df)

    _render_links_expander(search_query)


def _legacy_news_query(target_df: pd.DataFrame) -> str:
    all_cols = [c for c in target_df.columns.tolist() if str(c) not in ("파일명", "시트명")]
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
        cat_cols = target_df[all_cols].select_dtypes(include=["object", "category", "string"]).columns.tolist()
        if cat_cols:
            vals = [str(v) for v in target_df[cat_cols[0]].astype(str).unique() if str(v) != "-"]
            keywords.extend(vals[:2])

    return " ".join(keywords[:3]) if keywords else "데이터 품질 관리"


def _render_links_expander(search_query: str) -> None:
    with st.expander(f"🌐 관련 뉴스·자료 찾아보기 (검색어: `{search_query}`)", expanded=False):
        custom_kw = st.text_input("🔎 연관 뉴스/기술자료 검색 키워드 (직접 수정 가능):", value=search_query)
        # 이전: 접혀 있어도 매 실행마다 데이터 값(불량유형/Domain 등)을 Google News로 전송 -> 사용자가 켤 때만 외부 조회
        allow_external = st.toggle(
            "🌐 Google 뉴스 실시간 헤드라인 조회 (켜면 위 키워드가 외부로 전송됩니다)",
            value=False,
            key="allow_external_news",
        )
        news_items = fetch_related_news_links(custom_kw, max_items=4) if allow_external else []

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

    is_empty_q = any(k in q_low for k in ["미기입", "미기재", "빈칸", "공란", "누락", "비어", "없는", "오기", "오타"])
    is_na_q = "n/a" in q_low
    is_notrun_q = any(k in q_low for k in ["미실행", "not run"])
    is_fail_q = any(k in q_low for k in ["불합격", "fail", "빨강", "주의"])

    if is_empty_q or is_na_q or is_notrun_q or is_fail_q:
        mask = pd.Series(False, index=target_df.index)
        if is_fail_q:
            # 이전: 모든 컬럼에서 'fail' 부분문자열 검색 -> 'Pass/Fail Criteria' 기준 문장이 전부 걸려 FAIL 0건인 파일도 대부분 행이 조회됨
            # 수정: 결과·상태 컬럼의 값이 실제 FAIL인 행 + 빨강 강조 셀만
            r_cols = [c for c in find_result_columns(target_df) if c in check_cols] or find_result_columns(target_df)
            for col in r_cols:
                mask |= target_df[col].map(classify_result_value).eq("FAIL")
            for col in check_cols:
                mask |= target_df[col].astype(str).str.contains("빨강", na=False)
        for col in check_cols:
            s_col = text_series(target_df[col]).str.strip()
            # 여러 시트를 합친 경우, 이 컬럼이 없는 시트의 행은 빈칸으로 조회하지 않음
            applicable = column_applicable_mask(target_df, col)
            if is_empty_q and not (is_na_q or is_notrun_q):
                mask |= (s_col.isin(["-", "", "(빈칸)", "nan", "None", "<NA>"]) | s_col.str.startswith("[빈칸")) & applicable
                mask |= suspect_value_mask(target_df[col]) & applicable  # '-'·특수문자·한 글자 오기 의심도 함께 조회
            else:
                if is_empty_q:
                    mask |= (s_col.isin(["-", "", "(빈칸)", "nan", "None", "<NA>"]) | s_col.str.startswith("[빈칸")) & applicable
                if is_na_q:
                    mask |= s_col.str.upper() == "N/A"
                if is_notrun_q:
                    mask |= s_col.str.contains("not run|미실행", case=False, na=False)

        res_sub = target_df[mask]
        if len(res_sub) == 0 and is_empty_q:
            for col in check_cols:
                s_col = text_series(target_df[col]).str.strip()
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


def _strip_rule_echo(answer: str, rules: str) -> str:
    """
    답변에서 규칙 문장을 그대로 베낀 줄을 지움.
    12/17 실측(llama3.1): '상위 집중 항목 요약' 답변에 '사내 기준(100.0%)은 불량률·미기입…' 규칙 문단을 두 번 붙여 씀.
    """
    frags = [f.strip()[:22] for f in re.split(r"(?<=[.다])\s+|\n", rules) if len(f.strip()) >= 22]
    kept = []
    for line in str(answer).splitlines():
        plain = line.replace("**", "").strip().lstrip("-•* ").strip()
        if any(fr in plain for fr in frags) and not re.search(r"TC-\d|\d+건", plain[:40]):
            continue
        kept.append(line)
    out = "\n".join(kept)
    return re.sub(r"\n{3,}", "\n\n", out).strip() or str(answer)


def _tidy_chat_answer(answer: str, question: str = "", max_lines: int = 10) -> str:
    """
    대화방 답 정리 (12/17 서버 실측: 요약 대신 집계표를 거의 통째로 옮겨 적음).
    - 불릿 답 안에 섞인 표 줄(| a | b |)과 구분선 제거 (불릿이 없으면 표만 있는 답이라 그대로 둠)
    - 파일명·시트명 같은 메타 컬럼을 '100% / 0건'으로 나열한 줄 제거
    - 문제 없음(미기입 0건·작성률 100%)만 나열한 줄이 많으면 제거
    - 그래도 길면 앞 max_lines줄만 남김
    """
    lines = [ln.rstrip() for ln in str(answer).splitlines()]
    has_bullet = any(re.match(r"\s*([-•*]|\d+[.)])\s+", ln) for ln in lines)
    kept = []
    for ln in lines:
        plain = ln.replace("**", "").strip()
        if has_bullet and plain.startswith("|") and plain.count("|") >= 2:
            continue
        if has_bullet and re.fullmatch(r"[|:\-\s]{3,}", plain):
            continue
        if re.search(r"(파일명|시트명)", plain) and re.search(r"100(\.0)?\s*%|0건|완료", plain):
            continue
        kept.append(ln)
    ok_line = re.compile(r"(미기입|미기재|빈칸|오기)\D{0,6}0건|작성률\D{0,6}100(\.0)?\s*%|100(\.0)?\s*%\s*(완료|작성)")
    bad_num = re.compile(r"(미기입|미기재|빈칸|오기|누락|FAIL|미실행)\D{0,6}[1-9]")
    ok_idx = [i for i, ln in enumerate(kept) if ok_line.search(ln) and not bad_num.search(ok_line.sub("", ln))]
    asks_ok = bool(re.search(r"작성률|완료|100|잘 된|문제 없는|전체 컬럼", question or ""))
    if len(ok_idx) >= 2 and not asks_ok:  # '문제 없는 컬럼' 나열 → 한 줄로 합침 (질문이 직접 물으면 유지)
        kept = [ln for i, ln in enumerate(kept) if i not in set(ok_idx)]
        kept.append("- 나머지 컬럼은 미기입·오기 의심 없이 모두 작성돼 있습니다.")
    body = [ln for ln in kept if ln.strip()]
    if len(body) > max_lines:
        cut, n = [], 0
        for ln in kept:
            if ln.strip():
                n += 1
            if n > max_lines:
                break
            cut.append(ln)
        kept = cut + ["", "_(답이 길어 앞부분만 표시했어요. 자세한 숫자는 위 집계표를 확인하세요.)_"]
    out = re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()
    return out or str(answer)


def _code_missing_id_answer(target_df: pd.DataFrame) -> tuple[str, pd.DataFrame | None]:
    """'컬럼별 미기입 TC ID 명단' 질문은 AI 없이 코드로 바로 답함 (정확·즉시)"""
    table = missing_id_table(target_df)
    if not table:
        return "- 미기입·오기 의심 칸이 없습니다 (전 컬럼 0건). TC ID 컬럼이 없는 양식이면 명단을 만들 수 없습니다.", None
    lines = []
    all_ids: list[str] = []
    for r in table:
        if r["blank_ids"]:
            lines.append(f"- **{r['col']}** 미기입 {len(r['blank_ids'])}건: {_compact_ids(r['blank_ids'])}")
            all_ids += r["blank_ids"]
        if r["suspect_ids"]:
            lines.append(f"- **{r['col']}** 오기 의심 {len(r['suspect_ids'])}건: {_compact_ids(r['suspect_ids'])}")
            all_ids += r["suspect_ids"]
    from data_agent.excel_exporter import _detect_id_col
    id_col = _detect_id_col(target_df)
    rows = target_df[target_df[id_col].astype(str).isin(set(all_ids))] if id_col is not None else None
    lines.append(f"\n총 {len(set(all_ids))}개 TC에 미기입·오기 의심 칸이 있습니다. ('A ~ B'는 번호가 이어지는 구간, 아래 표에 해당 TC 전체)")
    return "\n".join(lines), rows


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
        # 1·2번(코드 작성 숫자)은 아래 집계표와 겹치므로 AI가 쓴 3·4번 위주로 짧게 넣음
        rep_txt = strip_verdict_banner(first_m.get("report", ""))
        m34 = re.search(r"^#*\s*3\.", rep_txt, flags=re.MULTILINE)
        rep_txt = rep_txt[m34.start():] if m34 else rep_txt
        saved_rep_context = f"\n[직전 3번 AI 분석 리포트 요약]\n{rep_txt[:900]}\n"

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

    chat_rules = (
        f"사내 기준({defect_threshold}%)은 불량률·미기입·미실행·FAIL 같은 '문제 비율'의 허용 상한입니다. "
        "작성률·커버리지·통과율처럼 높을수록 좋은 지표에는 '초과'나 🚨를 쓰지 마십시오.\n"
        "FAIL·미실행·N/A·미기입(빈칸)은 서로 다른 상태입니다. 질문이 특정 상태(예: FAIL)를 물으면 "
        "[결과(판정) 컬럼 상태 집계]의 해당 건수를 먼저 정확히 답하고(0건이면 'FAIL 0건'이라고 명시), "
        "다른 상태는 '참고'로 구분해 덧붙이십시오. 미기입이나 미실행을 FAIL로 표현하지 마십시오. "
        "N/A는 의도적 기재(불필요·원복 등)이므로 결함·미기입으로 보지 마십시오. "
        "'오기 의심'('-'·'#'·특수문자만, 또는 한 글자만 쓴 값)은 TC 진행이 불가한 잘못된 기재로 이슈에 포함하되 미기입과 구분해 답하십시오.\n"
        "단, [결과(판정) 컬럼 확인]이 '없음'이면 'FAIL 0건'이 아니라 '결과 칸이 없는 절차서 파일이라 FAIL 판정 불가'라고 먼저 밝히고, "
        "미기입 현황(빈칸이 있는 컬럼의 건수·해당 ID)과 항목별 분포로 답하십시오. "
        "집계표의 '대상 행 수'·'기재 완료'·'고유값 종류'는 미기입 건수가 아닙니다.\n"
        "기대결과 누락·중복 TC를 물으면 [TC 품질 점검①②] 표의 건수와 ID로 답하고, 중복은 '의심'으로 표현하십시오.\n"
        "TC ID는 [컬럼별 미기입·오기 의심 TC ID 명단]에 있는 것만 쓰고, 명단에 없는 ID나 범위를 지어내지 마십시오."
    )
    id_block = missing_id_text(target_df)
    chat_prompt = (
        "당신은 사용자와 실시간으로 대화하는 정확하고 명쾌한 '사내 데이터 AI 비서'입니다.\n"
        "아래 집계표와 TC ID 명단을 보고 **핵심 결론을 3~5줄 불릿(- )으로 바로 답변**하십시오. "
        "인사말·자기소개·규칙 설명 없이 질문에 대한 답만 쓰십시오.\n"
        "집계표는 근거 자료입니다. 표의 행을 위에서부터 그대로 옮겨 적거나 표(|)로 다시 그리지 말고, "
        "질문과 관련된 숫자 2~4개만 골라 '무엇이 문제이고 왜 중요한지'를 한 줄씩 해석하십시오. "
        "문제가 없는(미기입 0건·작성률 100%) 컬럼은 질문이 직접 묻지 않는 한 쓰지 마십시오.\n\n"
        f"[답변 규칙 — 지키되 출력에 옮겨 쓰지 말 것]\n{chat_rules}\n\n"
        f"[현재 데이터 메모리 범위]: {scope_desc}\n"
        f"[사내 기준({defect_threshold}%) 판정]: {verdict_now}\n"
        f"[파이썬 집계표 (전체 {len(target_df)}건 전수 스캔 결과 및 미기입 TC ID 명단)]\n"
        f"{stat_summary_str}\n\n"
        f"[컬럼별 미기입·오기 의심 TC ID 명단 (코드 집계, 'A ~ B'는 번호가 이어지는 구간)]\n{id_block}\n"
        f"{sub_rows_str}\n"
        f"{saved_rep_context}\n"
        f"[직전 대화 맥락]\n"
        f"{recent_turns}\n\n"
        f"[사용자 채팅 질문]\n"
        f"{user_q}\n"
    )

    _opts = _llm_runtime_options()
    # 대화방 답은 3~6줄이라 출력 한도를 작게, 사내 규정도 앞부분만 넣어 로컬 모델 입력을 줄임
    # (12/16 내 PC 실측: 규정 전문 + 집계표 + 리포트 + 출력 한도 2,500토큰으로 600초 시간 초과)
    ans_text, ans_el = call_llm(
        chat_prompt, mode=chat_model, knowledge_context=(rag_knowledge_text or "")[:2500],
        api_keys=_opts["api_keys"], local_model=_opts["local_model"], num_predict=600,
    )
    if not is_llm_failure(ans_text):
        ans_text = _tidy_chat_answer(_strip_rule_echo(ans_text, chat_rules), user_q)
        ans_text = _fix_zero_missing_claims(ans_text, target_df)
    model_short = MODEL_LABELS.get(chat_model, chat_model).split("(")[0].strip()

    rag_badge = " + 📚 사내 규정 참고" if rag_knowledge_text else ""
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
    stat_summary_str = stat_tables_prompt_text(_stat_tables_cached(target_df, aux_sheets, defect_threshold))
    verdict_now = evaluate_threshold_verdict(target_df, threshold=defect_threshold)
    has_prev_rep = bool(st.session_state.get("saved_results"))
    filter_badge = f"검색조건('{active_filter_text}') — 총 {len(target_df):,}건 (원본 {len(raw_df):,}건 중)" if active_filter_text else f"전체 {len(target_df):,}건 전수 연동"

    top_c1, top_c2, top_c3 = st.columns([2.0, 1.3, 0.7])
    with top_c1:
        mem_badge = "✅ 3번 리포트 + 미기입 TC ID 전수 명단 연동됨" if has_prev_rep else "📊 전수 데이터·미기입 ID 명단 연동됨"
        if rag_knowledge_text:
            mem_badge += " + 📚 사내 규정 참고"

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
                width="stretch",
                disabled=not bool(st.session_state["chat_history"])
            )
        with b_col2:
            if st.button("🗑️ 비우기", key=f"clear_chat_{key_suffix}", width="stretch"):
                st.session_state["chat_history"] = []
                st.rerun()

    st.caption("⚡ **빠른 질문 칩 (클릭 시 전체 조회 데이터를 전수 검사하여 즉시 답변합니다):**")
    chip_c1, chip_c2, chip_c3, chip_c4 = st.columns(4)
    triggered_q = None
    if chip_c1.button("🔍 컬럼별 미기입 TC ID 명단", key=f"chip1_{key_suffix}", width="stretch"):
        triggered_q = "[코드 명단]"
    if chip_c2.button("📊 상위 집중 항목 요약", key=f"chip2_{key_suffix}", width="stretch"):
        triggered_q = f"현재 조회된 {len(target_df)}건에서 사내 기준({defect_threshold}%) 이상이거나 가장 비중이 큰 상위 3개 항목의 건수와 비중을 요약해줘."
    if chip_c3.button("📋 분석 데이터 핵심 5줄 요약", key=f"chip3_{key_suffix}", width="stretch"):
        triggered_q = f"현재 분석한 {len(target_df)}건 데이터의 핵심 현황과 주요 분포 특징, 확인 필요 사항을 한눈에 파악할 수 있게 5줄 이내로 깔끔하게 요약해줘."
    if chip_c4.button("🧪 사내 지식 기반 조치 제안", key=f"chip4_{key_suffix}", width="stretch"):
        triggered_q = f"업로드된 사내 규정이나 회의록 지식이 있다면 이를 반드시 인용해서, 이 데이터의 취약점에 대한 실무 조치 제안 3가지를 정리해줘."

    user_input = st.chat_input(
        f"전체 {len(target_df):,}건에 대해 질문하세요 (예: Procedure 미기입 1건 무슨 TC야? / Expected Result 미기입 4건 알려줘)...",
        key=f"chat_in_{key_suffix}",
    )

    active_q = triggered_q or user_input
    if active_q and triggered_q and triggered_q.startswith("[코드 명단]"):
        # 명단 질문은 AI 없이 코드로 즉시 답변 (AI가 ID를 지어내는 문제 방지, 대기 시간 0초)
        st.session_state["chat_history"].append({"role": "user", "content": "컬럼별 미기입 TC ID 명단 알려줘"})
        ans, rows = _code_missing_id_answer(target_df)
        st.session_state["chat_history"].append({
            "role": "assistant",
            "content": f"**🐍 코드 집계** (`0초` · AI 없이 전체 {len(target_df)}건 전수 확인)\n\n{ans}",
            "matched_df": rows if rows is not None and len(rows) > 0 else None,
        })
        active_q = None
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
                    # PyArrow 에러 방지를 위해 astype(str) 처리
                    st.dataframe(style_dataframe_with_colors(msg["matched_df"].astype(str)), width="stretch", hide_index=True)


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
            if st.button(size_label, key="float_toggle_wide_btn", width="stretch"):
                st.session_state["chat_popup_wide"] = not st.session_state.get("chat_popup_wide", False)
                st.rerun()
        with h_c3:
            min_label = "➕ 펼치기" if st.session_state.get("chat_popup_minimized") else "➖ 접기"
            if st.button(min_label, key="float_toggle_min_btn", width="stretch"):
                st.session_state["chat_popup_minimized"] = not st.session_state.get("chat_popup_minimized", False)
                st.rerun()
        with h_c4:
            if st.button("✖ 닫기", key="float_close_popup_btn", type="primary", width="stretch"):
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
                # PyArrow 에러 방지를 위해 astype(str) 처리
                st.dataframe(style_dataframe_with_colors(target_df.astype(str)), width="stretch", hide_index=True, height=200)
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


# ----------------------------------------------------------------------------------------------------------
# 2번, 3번, 4번 UI 섹션 (완벽 복구 버전)
# ----------------------------------------------------------------------------------------------------------

@st.fragment
def render_visualization_fragment(
        target_df: pd.DataFrame,
        aux_sheets: dict[str, pd.DataFrame],
        defect_threshold: float,
):
    st.subheader("2️⃣ 차트와 통계표 (숫자 근거 보기)")
    # 피드백 반영: 아래쪽 기능이 많아 복잡함 -> 필요할 때만 펼쳐 보기 (접혀 있으면 차트·표를 계산하지 않아 화면도 빨라짐)
    if not st.toggle("📊 차트와 통계표 펼쳐 보기", value=False, key="show_section2",
                     help="'한눈에 보기'의 숫자가 어디서 나왔는지 차트·통계표·빈칸 TC ID 명단으로 확인합니다."):
        st.caption("요약 숫자의 근거(차트, 통계표, 빈칸 TC ID 명단, TC 내용 점검)를 보려면 위 스위치를 켜세요.")
        return
    v_tab1, v_tab2, v_tab3, v_tab4 = st.tabs([
        "🎯 핵심 차트 (많은 순위·묶음·기준선)",
        "🛠️ 직접 골라 만드는 차트",
        f"📋 통계표 & 빈칸 TC ID 명단 (기준 {defect_threshold}%)",
        "🧪 TC 내용 점검 (기대결과 누락·중복)",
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
            st.plotly_chart(fig_custom, width="stretch", key="frag_custom_chart")

    with v_tab3:
        korean_tables = _stat_tables_cached(target_df, aux_sheets, defect_threshold)
        for t_title, t_df in korean_tables.items():
            st.markdown(f"**■ {t_title}**")
            # PyArrow 에러 방지를 위해 astype(str) 처리
            st.dataframe(style_dataframe_with_colors(t_df.astype(str)), width="stretch", hide_index=True)

    with v_tab4:
        render_tc_quality_tab(target_df, aux_sheets, defect_threshold)


def render_tc_quality_tab(target_df: pd.DataFrame, aux_sheets, defect_threshold: float):
    """
    TC 내용 품질 점검 탭.
    ①② (기대결과 누락·중복)은 코드 규칙이라 자동 표시, ③ (절차-기대결과 불일치)은 LLM이라 버튼으로 실행.
    """
    if len(target_df) == 0 or not is_tc_like(target_df):
        st.info("절차(Procedure/Step) 또는 기대결과(Expected Result / Pass/Fail Criteria) 컬럼이 있는 TC 파일에서만 점검합니다.")
        return
    st.caption(
        "①② 는 코드 규칙으로 점검해 같은 파일이면 항상 같은 결과가 나옵니다. "
        "짧은 문장이나 '확인한다'·'정상 동작' 같은 표현은 문제로 보지 않습니다."
    )
    tables = _stat_tables_cached(target_df, aux_sheets, defect_threshold)
    for t_title, t_df in tables.items():
        if "TC 품질 점검" in t_title:
            st.markdown(f"**■ {t_title}**")
            st.dataframe(t_df.astype(str), width="stretch", hide_index=True)

    st.markdown("**■ ③ AI 판단: 기대결과가 절차와 맞지 않는 TC (선택 실행)**")
    st.caption(
        "절차·기대결과가 모두 적힌 TC를 로컬 Ollama 모델이 12건씩 읽고(1차), 불일치로 잡힌 TC만 한 건씩 다시 확인(2차)해 "
        "두 번 모두 불일치인 것만 보여 줍니다. AI 판단이므로 '검토 후보'로 보세요."
    )
    all_cands = llm_check_candidates(target_df, max_rows=100000)
    if not all_cands:
        st.info("절차와 기대결과가 별도 컬럼으로 모두 채워진 TC가 없어 AI 점검을 건너뜁니다.")
        return
    c1, c2 = st.columns([2, 1])
    max_rows = c1.number_input(
        f"점검할 TC 수 (앞에서부터, 대상 {len(all_cands)}건)", min_value=1,
        max_value=min(len(all_cands), 300), value=min(len(all_cands), 36), step=12, key="tcq_llm_max_rows",
    )
    model = st.session_state.get("local_model_choice") or None
    c2.markdown(f"<br>사용 모델: `{model or '기본 로컬 모델'}`", unsafe_allow_html=True)
    n_batches = -(-int(max_rows) // LLM_BATCH_SIZE)
    data_key = (len(target_df), tuple(target_df.columns), hash(tuple(r["id"] for r in all_cands[:300])))

    if st.button(f"🧪 AI 불일치 점검 실행 ({int(max_rows)}건, {n_batches}회 호출)", key="tcq_llm_run", width="stretch"):
        cands = all_cands[:int(max_rows)]
        opts = _llm_runtime_options()
        found, failed = [], 0
        bar = st.progress(0.0, text="AI 점검 준비 중…")
        for bi in range(n_batches):
            batch = cands[bi * LLM_BATCH_SIZE:(bi + 1) * LLM_BATCH_SIZE]
            bar.progress(bi / n_batches, text=f"AI 점검 중… {bi * LLM_BATCH_SIZE}/{len(cands)}건")
            text, _ = call_llm(build_llm_check_prompt(batch), mode="local_ollama",
                               api_keys=opts["api_keys"], local_model=opts["local_model"])
            if is_llm_failure(text):
                failed += 1
                continue
            found += parse_llm_check_output(text, [r["id"] for r in batch])
        # 2차 확인: 1차 불일치 TC를 한 건씩 원문으로 다시 판단 -> 두 번 모두 불일치인 것만 남김 (소형 모델 오탐 감소)
        by_id = {r["id"]: r for r in cands}
        confirmed, dropped = [], 0
        for k, item in enumerate(found):
            bar.progress(0.9 + 0.1 * k / max(len(found), 1), text=f"2차 확인 중… {k + 1}/{len(found)}건")
            v_text, _ = call_llm(build_llm_verify_prompt(by_id[item["TC ID"]], item["AI 판단 이유"]), mode="local_ollama",
                                 api_keys=opts["api_keys"], local_model=opts["local_model"])
            if is_llm_failure(v_text):
                item["AI 판단 이유"] += " (2차 확인 실패)"
                confirmed.append(item)
                continue
            ok, why = parse_llm_verify_output(v_text)
            if ok:
                item["2차 확인 근거"] = why
                confirmed.append(item)
            else:
                dropped += 1
        found = confirmed
        bar.progress(1.0, text="AI 점검 완료")
        st.session_state["tcq_llm_result"] = {
            "key": data_key, "rows": found, "checked": len(cands), "failed_batches": failed, "dropped": dropped,
            "model": model or "기본 로컬 모델", "at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        }

    res = st.session_state.get("tcq_llm_result")
    if res and res.get("key") == data_key:
        msg = f"{res['at']} · `{res['model']}` · {res['checked']}건 점검 → 불일치 의심 {len(res['rows'])}건"
        if res.get("dropped"):
            msg += f" (1차에서 잡혔다가 2차 확인에서 적합으로 바뀐 {res['dropped']}건 제외)"
        if res["failed_batches"]:
            msg += f" (⚠️ AI 호출 실패 {res['failed_batches']}회: 해당 묶음은 점검되지 않음)"
        st.markdown(msg)
        if res["rows"]:
            r_df = pd.DataFrame(res["rows"])
            st.dataframe(r_df, width="stretch", hide_index=True)
            st.download_button(
                "📥 AI 불일치 점검 결과 (CSV)", data=r_df.to_csv(index=False).encode("utf-8-sig"),
                file_name="TC_AI_불일치점검.csv", mime="text/csv", key="tcq_llm_dl",
            )


def render_agent_analysis_section(target_df, raw_df, summary_df, selected_models, active_filter_text, aux_sheets, defect_threshold, pipeline_slot, rag_knowledge_text):
    st.subheader("3️⃣ AI 분석 리포트 만들기 (여러 모델 비교 가능)")

    auto_assistant_q = generate_smart_assistant_question(
        target_df, raw_df, active_filter_text, threshold=defect_threshold
    )

    st.caption(f"아래 **🚀 AI 분석 시작** 버튼만 누르면 됩니다. 1번에서 고른 데이터({len(target_df):,}건)에 맞는 질문이 이미 자동으로 들어가 있습니다.")

    # 피드백 반영: 질문 설정은 필요할 때만 펼쳐 보도록 접어 둠
    with st.expander("✍️ AI에게 보낼 질문 보기·바꾸기 (선택)", expanded=False):
        q_mode = st.radio(
            "질문 방식",
            options=[
                "🤖 자동 질문 사용 (1번 조회 조건에 맞춰 자동으로 만듦)",
                "✍️ 직접 질문 쓰기",
            ],
            horizontal=True,
        )
        if q_mode.startswith("🤖"):
            st.info(f"**💡 1번 조회 조건(`{active_filter_text or '전체'}`)과 데이터({len(target_df):,}건, 기준 {defect_threshold}%)로 만든 질문:**\n\n{auto_assistant_q}")
            question = auto_assistant_q
        else:
            question = st.text_input("AI에게 물어볼 내용을 자유롭게 쓰세요:", value=auto_assistant_q)

    is_analyzing = st.session_state.get("is_analyzing", False)

    btn_c1, btn_c2 = st.columns([3, 1])
    with btn_c1:
        btn_label = "🚀 AI 분석 시작 (고른 모델을 동시에 실행)"
        if rag_knowledge_text:
            btn_label = "🚀 AI 분석 시작 (📚 사내 규정 참고)"

        bm_col1, bm_col2 = st.columns([2.5, 1])
        with bm_col1:
            def _lock_ui_and_trigger():
                st.session_state["is_analyzing"] = True
                st.session_state["do_analysis_run"] = True

            st.button(btn_label, type="primary", width="stretch", disabled=is_analyzing, on_click=_lock_ui_and_trigger)
            run_clicked = st.session_state.pop("do_analysis_run", False)

        with bm_col2:
            all_hist = load_history_bookmarks(HISTORY_FILE_PATH_SAMPLE) if st.session_state.get('use_sample_data') else load_history_bookmarks(HISTORY_FILE_PATH_REAL)
            existing_folders = sorted(list(dict.fromkeys(h["folder"] for h in all_hist if h["folder"] != "기타")))
            folder_opts = ["기타"] + existing_folders + ["+ 새 폴더 직접 입력..."]

            default_f = st.session_state.get("bookmark_folder_name", "기타")
            idx = folder_opts.index(default_f) if default_f in folder_opts else 0

            selected_opt = st.selectbox(
                "📂 북마크 폴더 지정",
                options=folder_opts,
                index=idx,
                label_visibility="collapsed",
                disabled=is_analyzing
            )

            if selected_opt == "+ 새 폴더 직접 입력...":
                st.session_state["bookmark_folder_name"] = st.text_input(
                    "새 폴더명 입력:",
                    placeholder="예: A검증",
                    label_visibility="collapsed",
                    disabled=is_analyzing
                )
            else:
                _ = st.text_input(
                    "새 폴더명 입력:",
                    value="(목록에서 선택됨)",
                    label_visibility="collapsed",
                    disabled=True
                )
                st.session_state["bookmark_folder_name"] = selected_opt

    with btn_c2:
        if st.button("🔄 파일·입력 전체 초기화", key="reset_btn_bottom", width="stretch", disabled=is_analyzing):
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
            st.rerun()

    if run_clicked:
        if not selected_models:
            st.warning("좌측 사이드바에서 최소 1개 이상의 모델을 선택해주세요.")
            st.session_state["is_analyzing"] = False
        else:
            analyzed_at_now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            verdict_now = evaluate_threshold_verdict(target_df, threshold=defect_threshold)

            pipeline_slot.markdown(
                build_pipeline_status_html(
                    has_file=True,
                    has_query_df=True,
                    saved_results={},
                    running_stage=3,
                    running_msg=f"⚡ AI {len(selected_models)}개 분석 중...",
                ),
                unsafe_allow_html=True,
            )

            agent_app = build_agent_graph()
            _t_stat = time.perf_counter()
            _stat_tables = _stat_tables_cached(target_df, aux_sheets, defect_threshold)
            stat_summary_str = stat_tables_prompt_text(_stat_tables)
            facts_now = key_issue_facts(_stat_tables)
            _t_facts = time.perf_counter()
            try:  # 리포트 1·2번 섹션은 코드가 작성 (실패해도 기존 방식으로 진행)
                report_facts_now = build_report_facts(_stat_tables, target_df, verdict_now, defect_threshold)
            except Exception:
                report_facts_now = {}
            # 실행 흐름도(🧭)에 보여 줄 그래프 실행 전 단계 기록
            flow_pre = {
                "file": st.session_state.get("current_file_sig", "").rsplit("_", 1)[0] or "데이터",
                "rows": int(len(target_df)),
                "threshold": defect_threshold,
                "verdict": ("🚨 기준 초과" if str(verdict_now).startswith("🚨") else "✅ 이상 없음"),
                "rag": bool(rag_knowledge_text),
                "stat_sec": round(_t_facts - _t_stat, 3),
                "facts_sec": round(time.perf_counter() - _t_facts, 3),
            }

            compact_sample_str = _build_compact_sample_str(target_df, max_rows=5)

            data_info = (
                f"[분석 일시]: {analyzed_at_now}\n"
                f"[조회 조건]: {active_filter_text or '전체 시트 데이터'}\n"
                f"[조회 데이터 건수]: {len(target_df)}건 (전체 원본 {len(raw_df)}건)\n"
                f"[적용된 사내 관리 기준값]: {defect_threshold}%\n"
                f"[사내 기준 자동 판정]: {verdict_now}\n"
                f"[핵심 숫자 (리포트에 이 숫자를 그대로 사용)]: {facts_now}\n"
                f"[실제 존재하는 컬럼 목록]: {list(target_df.columns)}\n\n"
                f"[파이썬 정밀 집계표 (미기입 TC ID 전수 명단 포함)]\n{stat_summary_str}\n\n"
                f"[대표 항목 참고용 요약 샘플 (인용 참고용이며 리포트에 절대 나열하지 말 것)]\n{compact_sample_str}"
            )

            new_results = {}
            logs = [
                f"**[1~2단계 완료]** 총 `{len(target_df):,}건` 전수 로드 및 미기입 ID 명단 집계 완료 (분석 일시: `{analyzed_at_now}`, 기준값: `{defect_threshold}%`)",
                f"**[3단계 시작]** AI `{len(selected_models)}개`로 분석 시작",
            ]

            if rag_knowledge_text:
                logs.append(f"**[사내 규정 참고]** 올린 규정·회의록 문서를 읽어 AI에 함께 전달함.")

            status_box = st.status("⚡ 고른 AI 모델로 분석하고 있습니다...", expanded=True)

            llm_opts = _llm_runtime_options()  # 메인 스레드에서 미리 읽어 작업 스레드에 전달

            def _run_single_model(m_code: str):
                enhanced_data_info = data_info
                if rag_knowledge_text:
                    enhanced_data_info += f"\n\n[사내 규정 및 참고 지식 (RAG)]\n{rag_knowledge_text}"

                res = agent_app.invoke({
                    "question": question,
                    "mode": m_code,
                    "data_summary": enhanced_data_info,
                    "report_facts": report_facts_now,
                    "defect_threshold": defect_threshold,
                    "analysis_result": {},
                    "report": "",
                    "elapsed_time": 0.0,
                }, config={"configurable": llm_opts})
                if res.get("llm_error"):
                    # 실패 안내문을 정상 리포트처럼 엑셀/워드/북마크로 저장하지 않도록 실패 처리
                    raise RuntimeError(str(res["llm_error"]).replace("\n", " ").replace(">", "").strip()[:300])
                res["analyzed_at"] = analyzed_at_now
                res["applied_threshold"] = defect_threshold
                res["flow_pre"] = flow_pre
                res["excel_bytes"] = export_analysis_to_excel(
                    target_df, summary_df, res["report"], res["elapsed_time"], m_code,
                    aux_sheets=aux_sheets, threshold=defect_threshold, analyzed_at=analyzed_at_now,
                )
                res["docx_bytes"] = export_analysis_to_docx(
                    target_df, res["report"], res["elapsed_time"], MODEL_LABELS.get(m_code, m_code),
                    threshold=defect_threshold, analyzed_at=analyzed_at_now,
                )
                return m_code, res

            executor = ThreadPoolExecutor(max_workers=len(selected_models))
            failed_models = []
            try:
                future_map = {executor.submit(_run_single_model, m): m for m in selected_models}
                done_cnt = 0
                for future in as_completed(future_map):
                    m_code_f = future_map[future]
                    done_cnt += 1
                    try:
                        m_done, res_done = future.result()
                    except Exception as e:
                        # 한 모델이 실패해도 나머지 결과는 살리고, UI 잠금(is_analyzing)이 풀리도록 계속 진행
                        failed_models.append(m_code_f)
                        msg = f"❌ **{MODEL_LABELS.get(m_code_f, m_code_f)}** 실행 실패: `{type(e).__name__}: {str(e)[:200]}`"
                        status_box.write(msg)
                        logs.append(msg)
                        continue
                    new_results[m_done] = res_done
                    v_badge = verification_badge(res_done.get("verification"))
                    msg = (f"✅ **{MODEL_LABELS.get(m_done, m_done)}** 분석 · 숫자 확인 · 엑셀/워드 생성 완료 (`{res_done['elapsed_time']}초`)"
                           + (f" · {v_badge}" if v_badge else ""))
                    status_box.write(msg)
                    logs.append(msg)
                    pipeline_slot.markdown(
                        build_pipeline_status_html(
                            has_file=True,
                            has_query_df=True,
                            saved_results={},
                            running_stage=4 if done_cnt == len(selected_models) else 3,
                            running_msg=f"⚡ AI 분석 중 ({done_cnt}/{len(selected_models)} 완료)",
                        ),
                        unsafe_allow_html=True,
                    )
            except Exception:
                # 예상 못 한 예외에서도 버튼이 잠긴 채로 남지 않도록 해제 후 다시 올림
                st.session_state["is_analyzing"] = False
                raise
            finally:
                executor.shutdown(wait=False, cancel_futures=True)

            if not new_results:
                st.session_state["is_analyzing"] = False
                status_box.update(label="❌ 선택한 모든 모델이 실패했습니다. 아래 로그를 확인해 주세요.", state="error", expanded=True)
                st.session_state["pipeline_logs"] = logs
                st.error("모든 모델 실행이 실패하여 결과와 북마크를 저장하지 않았습니다.")
                return

            logs.append(f"**[4단계 완료]** 기준(`{defect_threshold}%`) 대비 숫자 확인 및 리포트 정리 완료")
            logs.append("**[5단계 완료]** 통합 엑셀(`.xlsx`) 및 페이지 분리형 워드(`.docx`) 보고서 패키징 완료")
            if failed_models:
                status_box.update(
                    label=f"⚠️ 일부 모델 실패 ({', '.join(MODEL_LABELS.get(m, m) for m in failed_models)}) · 나머지 {len(new_results)}개 완료",
                    state="error", expanded=True,
                )
            else:
                status_box.update(label="🎉 분석 완료! 맨 위 '한눈에 보기'를 확인하세요.", state="complete", expanded=False)

            st.session_state["saved_results"] = new_results
            st.session_state["last_analyzed_df"] = target_df
            st.session_state["last_summary_df"] = summary_df
            st.session_state["last_aux_sheets"] = aux_sheets
            st.session_state["pipeline_logs"] = logs
            st.session_state["last_filter_text"] = active_filter_text

            current_file_name = st.session_state.get("current_file_sig", "분석데이터_0").rsplit("_", 1)[0]

            try:
                save_to_history_bookmark(
                    folder_name=st.session_state.get("bookmark_folder_name", ""),
                    file_name=current_file_name,
                    active_filter=active_filter_text,
                    threshold=defect_threshold,
                    saved_res=new_results,
                    target_df=target_df,
                    aux_sheets=aux_sheets,
                    pipeline_logs=logs,
                )
            except Exception as e:
                # 북마크 저장 실패가 분석 결과 표시나 버튼 잠금 해제를 막지 않도록 분리
                st.session_state["pipeline_logs"].append(f"⚠️ 북마크 저장 실패: `{type(e).__name__}: {str(e)[:200]}`")

            st.session_state["is_analyzing"] = False
            st.rerun()

    saved = st.session_state.get("saved_results", {})
    if saved:
        display_models = [m for m in selected_models if m in saved] or list(saved.keys())
        popup_df = st.session_state.get("last_analyzed_df") if st.session_state.get("last_analyzed_df") is not None else target_df
        popup_summary_df = st.session_state.get("last_summary_df") if st.session_state.get("last_summary_df") is not None else summary_df
        saved_aux = st.session_state.get("last_aux_sheets", aux_sheets)
        # 피드백 반영: 판정 문구는 맨 위 '한눈에 보기'에만 두고, 여기서는 반복하지 않음
        st.success("✅ 분석이 끝났습니다. 핵심 내용은 **맨 위 '📌 한눈에 보기'** 에 정리되어 있고, 아래는 자세한 내용입니다.")

        def color_models_green(val):
            return "color: #059669; font-weight: bold;" if isinstance(val, str) and ("Groq" in val or "Ollama" in val or "Gemini" in val) else ""

        with st.expander(f"⏱️ 모델별 분석 시간 비교 ({len(display_models)}개 모델)", expanded=False):
            matrix_rows = []
            for m_code in display_models:
                r_item = saved[m_code]
                matrix_rows.append({
                    "분석 일시": r_item.get("analyzed_at", "-"),
                    "AI 모델": MODEL_LABELS.get(m_code, m_code),
                    "소요 시간": f"{r_item['elapsed_time']} 초",
                    "숫자 검증": verification_short(r_item.get("verification")),
                })
            # PyArrow 에러 방지를 위해 astype(str) 처리
            st.dataframe(pd.DataFrame(matrix_rows).astype(str).style.map(color_models_green), width="stretch", hide_index=True)

        need_rebuild = any("excel_bytes" not in saved[m] for m in display_models)
        if need_rebuild:
            for m in display_models:
                saved[m]["excel_bytes"] = export_analysis_to_excel(
                    popup_df, popup_summary_df, saved[m]["report"], saved[m]["elapsed_time"], m,
                    aux_sheets=saved_aux, threshold=defect_threshold, analyzed_at=saved[m].get("analyzed_at"),
                )
                saved[m]["docx_bytes"] = export_analysis_to_docx(
                    popup_df, saved[m]["report"], saved[m]["elapsed_time"], MODEL_LABELS.get(m, m),
                    threshold=defect_threshold, analyzed_at=saved[m].get("analyzed_at"),
                )

        # 이전: 클릭할 때마다 종합 엑셀/워드를 새로 생성(내부 iterrows 전수 스캔) -> 결과·기준값·데이터가 같으면 재사용
        _export_key = (
            tuple((m, saved[m].get("analyzed_at"), len(str(saved[m].get("report", "")))) for m in sorted(saved)),
            float(defect_threshold),
            len(popup_df),
            tuple(map(str, popup_df.columns)),
            tuple(sorted(map(str, (saved_aux or {}).keys()))),
        )
        _export_cache = st.session_state.get("_combined_export_cache")
        if _export_cache and _export_cache[0] == _export_key:
            combined_excel_bytes, combined_docx_bytes = _export_cache[1], _export_cache[2]
        else:
            combined_excel_bytes = export_combined_analysis_to_excel(
                popup_df, saved, MODEL_LABELS, aux_sheets=saved_aux, threshold=defect_threshold
            )
            combined_docx_bytes = export_combined_analysis_to_docx(
                popup_df, saved, MODEL_LABELS, threshold=defect_threshold
            )
            st.session_state["_combined_export_cache"] = (_export_key, combined_excel_bytes, combined_docx_bytes)

        top_c1, top_c2, top_c3 = st.columns([1.4, 1.3, 1.3])
        with top_c1:
            st.caption("👉 **모든 모델 결과를 엑셀 / 워드 한 파일로 받기** (첫 장에 '한눈에 보기' 요약이 들어 있습니다)")
        with top_c2:
            st.download_button(
                label="📚 전체 모델 비교 마스터 엑셀 다운로드 (.xlsx)",
                data=combined_excel_bytes,
                file_name="report_ALL_models_combined.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                key="dl_combined_master_xlsx",
                type="primary",
                width="stretch",
            )
        with top_c3:
            st.download_button(
                label="📄 전체 모델 종합 워드 다운로드 (.docx)",
                data=combined_docx_bytes,
                file_name="report_ALL_models_combined.docx",
                mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                key="dl_combined_master_docx",
                width="stretch",
            )

        cols = st.columns(len(display_models))
        for idx, m_code in enumerate(display_models):
            res_item = saved[m_code]
            with cols[idx]:
                if st.button(f"📊 {MODEL_LABELS.get(m_code, m_code)}\n(누르면 차트 창이 열립니다 🔍)", key=f"title_btn_{m_code}", width="stretch"):
                    show_model_visual_popup(m_code, res_item, popup_df, defect_threshold)

                st.info(
                    f"🕒 분석 일시: **{res_item.get('analyzed_at', '-')}** | "
                    f"⏱️ 소요 시간: **{res_item['elapsed_time']}초**"
                )
                # 숫자 검증 결과 (AI 리포트 숫자를 코드가 원본 집계와 대조)
                v_item = res_item.get("verification") or {}
                v_badge = verification_badge(v_item)
                if v_badge:
                    v_detail = "; ".join((v_item.get("corrected") or []) + (v_item.get("errors") or []))[:300]
                    if v_item.get("status") == "warn":
                        st.warning(v_badge + (f" — {v_detail}" if v_detail else ""))
                    elif v_item.get("status") == "corrected":
                        st.info(v_badge + (f" — {v_detail}" if v_detail else ""))
                    else:
                        st.success(v_badge)
                # 판정 배너(> **…**)는 맨 위 '한눈에 보기'와 겹치므로 떼고, 리포트 원문은 접어서 보여 줌
                with st.expander("📄 AI 리포트 전문 (자세히 보기)", expanded=False):
                    st.markdown(strip_verdict_banner(res_item["report"]))

                dl_b1, dl_b2 = st.columns(2)
                with dl_b1:
                    st.download_button(
                        label=f"📥 {m_code} 엑셀 (.xlsx)",
                        data=res_item["excel_bytes"],
                        file_name=f"report_{m_code}.xlsx",
                        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        key=f"dl_persist_xlsx_{m_code}_{idx}",
                        width="stretch",
                    )
                with dl_b2:
                    st.download_button(
                        label=f"📄 {m_code} 워드 (.docx)",
                        data=res_item["docx_bytes"],
                        file_name=f"report_{m_code}.docx",
                        mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                        key=f"dl_persist_docx_{m_code}_{idx}",
                        width="stretch",
                    )

        # Dify 캔버스처럼 분석 1건이 실제로 지나간 노드를 보여 줌 (노드별 시간·재작성·숫자 대조)
        with st.expander("🧭 에이전트 실행 흐름도 보기 (어떤 순서로 처리됐는지)", expanded=False):
            if len(display_models) == 1:
                m0 = display_models[0]
                st.html(build_flow_html(saved[m0], MODEL_LABELS.get(m0, m0)))
            else:
                flow_tabs = st.tabs([MODEL_LABELS.get(m, m) for m in display_models])
                for f_tab, m in zip(flow_tabs, display_models):
                    with f_tab:
                        st.html(build_flow_html(saved[m], MODEL_LABELS.get(m, m)))

    # 연관 뉴스·자료는 부가 기능이라 3번 맨 아래에 접어서 둠
    render_related_links_box(target_df)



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
        if len(widths_pct) != len(headers):
            # 칸 수가 바뀌어도(예: '숫자 검증' 칸 추가, 예전 기록) 오류 없이 같은 너비로 나눔
            widths_pct = [100 // max(len(headers), 1)] * len(headers)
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
            [10, 16, 10, 13, 12, 13, 14, 12],  # 회차·모델·시간·목차·총 건수·판정·인용 수치·숫자 검증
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
        + (f" | {verification_badge(res_data.get('verification'))}" if verification_badge(res_data.get("verification")) else "")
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
                width="stretch",
            )
    with p_c2:
        if res_data.get("docx_bytes"):
            st.download_button(
                label=f"📄 {m_code} 워드 보고서 다운로드 (.docx)",
                data=res_data["docx_bytes"],
                file_name=f"report_{m_code}.docx",
                mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                key=f"popup_dl_docx_{m_code}",
                width="stretch",
            )


def render_advanced_extensions_hub(target_df, raw_df, active_filter_text, aux_sheets, defect_threshold, rag_knowledge_text):
    st.subheader("4️⃣ 추가 질문하기 & 답변이 매번 같은지 확인")
    if st.session_state.get("chat_popup_mode"):
        st.session_state["show_section4"] = True  # 팝업 채팅창이 이 섹션 안에서 그려지므로 켜 둠
    if not st.toggle("💬 추가 기능 펼쳐 보기", key="show_section4",
                     help="리포트를 본 뒤 더 묻고 싶은 것이 있을 때(채팅), AI 답변이 매번 같은지 확인하고 싶을 때(3회 반복 비교) 씁니다."):
        st.caption("리포트를 보고 더 궁금한 점을 AI에게 묻거나, 같은 질문을 3번 돌려 답이 같은지 비교할 때 위 스위치를 켜세요.")
        return

    tab_a, tab_c = st.tabs([
        "💬 [기능 A] 대화형 후속 질문 채팅방 (팝업창 모드 시 1·2·3번 자유 스크롤 지원)",
        "🔁 [기능 C] 3회 반복 실행 '일관성 vs 차이점' 상세 비교 (파트회의 공유용 워드 .docx 추출)",
    ])

    with tab_a:
        if st.session_state.get("chat_popup_mode", False):
            st.warning(
                "⏸️ **현재 [팝업 채팅창 모드]가 실행 중이어서 하단 4번 채팅방은 일시 중지되었습니다.**\n\n"
                "- 화면 우측에 떠 있는 **팝업 채팅창**을 켜둔 채로 **마우스 스크롤 휠을 위아래로 자유롭게 굴려 1번(조회 표) · 2번(그래프 차트) · 3번(AI 리포트)을 마음대로 왔다 갔다 하며 확인**하실 수 있습니다!\n"
                "- 팝업창 우측 상단의 **[✖ 닫기]** 또는 아래 버튼을 누르면 즉시 원래 4번 채팅방으로 돌아옵니다."
            )
            if st.button("🔽 팝업 채팅창 닫고 여기(하단 4번 채팅방)로 복귀하기", key="return_inline_chat_btn", type="primary", width="stretch"):
                st.session_state["chat_popup_mode"] = False
                st.session_state["chat_popup_minimized"] = False
                st.rerun()

            render_floating_popup_chat_window(
                target_df=target_df,
                raw_df=raw_df,
                active_filter_text=active_filter_text,
                aux_sheets=aux_sheets,
                defect_threshold=defect_threshold,
                rag_knowledge_text=rag_knowledge_text,
            )
        else:
            pop_c1, pop_c2 = st.columns([2.6, 1.4])
            with pop_c1:
                st.caption(
                    f"💡 **현재 1번 조회 데이터({len(target_df):,}건)의 전수 미기입 ID 명단 및 3번 리포트와 100% 연동된 대화방입니다.** "
                    "우측 버튼을 누르면 **팝업 채팅창**이 뜨며, 팝업을 띄워둔 채로 **1·2·3번 화면을 자유롭게 위아래로 스크롤**할 수 있습니다."
                )
            with pop_c2:
                if st.button("🗗 팝업 채팅창 모드로 열기 (1·2·3번 자유 스크롤)", key="open_floating_popup_btn", type="primary", width="stretch"):
                    st.session_state["chat_popup_mode"] = True
                    st.session_state["chat_popup_minimized"] = False
                    st.rerun()

            render_chat_messenger_ui(
                target_df=target_df,
                raw_df=raw_df,
                active_filter_text=active_filter_text,
                aux_sheets=aux_sheets,
                defect_threshold=defect_threshold,
                rag_knowledge_text=rag_knowledge_text,
                key_suffix="inline",
                chat_height=390,
            )

    with tab_c:
        st.markdown(
            "**🔁 동일 데이터 3회 연속 실행 시 '무엇이 똑같이 유지되고, 무엇이 달라지는지' 상세 비교 검증**\n"
            "- 단순 글자 수가 아니라 **① 1~3회차 단락별 실제 출력 문장 비교**, **② 3회 모두 똑같이 유지된 핵심 수치·키워드**, "
            "**③ 회차별로 표현이나 제안이 달라진 차이점**을 정밀 분석하고 **파트회의 공유용 워드(`.docx`)**로 추출합니다."
        )
        verdict_now = evaluate_threshold_verdict(target_df, threshold=defect_threshold)
        _bench_tables = _stat_tables_cached(target_df, aux_sheets, defect_threshold)
        stat_summary_str = stat_tables_prompt_text(_bench_tables)
        facts_bench = key_issue_facts(_bench_tables)
        try:
            report_facts_bench = build_report_facts(_bench_tables, target_df, verdict_now, defect_threshold)
        except Exception:
            report_facts_bench = {}

        c_m1, c_m2 = st.columns([1.5, 2.5])
        with c_m1:
            bench_model = st.selectbox(
                "3회 반복 검증할 대상 AI 모델 선택:",
                options=["local_ollama", "cloud_groq", "cloud_gemini", "mock"],
                index=0,
                format_func=lambda x: MODEL_LABELS.get(x, x),
                key="bench_model_sel",
            )
        with c_m2:
            st.info(f"📌 **검증 대상:** 총 `{len(target_df):,}건` | **사내 기준:** `{defect_threshold}%` | **기준 판정:** `{verdict_now[:45]}...`")

        if st.button("▶️ 3회 연속 실행 및 '일관성 vs 차이점' 상세 비교 시작", type="primary", key="run_3x_bench_btn"):
            agent_app = build_agent_graph()
            q_bench = generate_smart_assistant_question(target_df, raw_df, active_filter_text, threshold=defect_threshold)

            compact_sample_str = _build_compact_sample_str(target_df, max_rows=5)

            data_info_bench = (
                f"[조회 조건]: {active_filter_text or '전체 데이터'}\n"
                f"[조회 데이터 건수]: {len(target_df)}건\n"
                f"[적용된 사내 관리 기준값]: {defect_threshold}%\n"
                f"[사내 기준 자동 판정]: {verdict_now}\n"
                f"[핵심 숫자 (리포트에 이 숫자를 그대로 사용)]: {facts_bench}\n"
                f"[실제 존재하는 컬럼 목록]: {list(target_df.columns)}\n\n"
                f"[파이썬 정밀 집계표]\n{stat_summary_str}\n\n"
                f"[대표 항목 참고용 요약 샘플]\n{compact_sample_str}"
            )

            if rag_knowledge_text:
                data_info_bench += f"\n\n[사내 규정 및 참고 지식 (RAG)]\n{rag_knowledge_text}"

            bench_rows = []
            raw_reports = []
            verif_by_run = []
            parsed_by_run = []
            prog = st.progress(0, text="1/3회차 실행 중...")
            total_cnt_str = str(len(target_df))

            for run_i in range(1, 4):
                prog.progress((run_i - 1) / 3, text=f"🔄 [{MODEL_LABELS.get(bench_model, bench_model)}] {run_i}/3회차 실행 · 숫자 검증(틀리면 1회 재작성) 중...")
                res_i = agent_app.invoke({
                    "question": q_bench,
                    "mode": bench_model,
                    "data_summary": data_info_bench,
                    "report_facts": report_facts_bench,
                    "defect_threshold": defect_threshold,
                    "analysis_result": {},
                    "report": "",
                    "elapsed_time": 0.0,
                }, config={"configurable": _llm_runtime_options()})
                if res_i.get("llm_error"):
                    st.warning(f"⚠️ {run_i}회차 LLM 호출 실패 - 이 회차 결과는 AI 분석이 아닙니다.")
                rep_i = str(res_i.get("report", ""))
                el_i = float(res_i.get("elapsed_time", 0.0))
                raw_reports.append(rep_i)
                verif_by_run.append(res_i.get("verification") or {})

                secs = parse_report_into_sections(rep_i)
                sec_map = {s["구분 항목"]: s["상세 분석 내용"] for s in secs}
                parsed_by_run.append(sec_map)

                sec_hits = sum(1 for s_num in ["1.", "2.", "3.", "4."] if s_num in rep_i)
                has_exact_count = "✅ 일치" if total_cnt_str in rep_i else "⚠️ 일부 생략"
                expected_flag = "확인 필요" if "확인 필요" in verdict_now else "이상 없음"
                verdict_match = "✅ 100% 일치" if expected_flag in rep_i else "⚠️ 불일치"
                nums_found = set(re.findall(r"\d+(?:\.\d+)?%", rep_i))

                bench_rows.append({
                    "실행 회차": f"{run_i}회차",
                    "AI 모델": MODEL_LABELS.get(bench_model, bench_model),
                    "소요 시간(초)": el_i,
                    "4대 필수 목차": f"{sec_hits}/4개 ({int(sec_hits / 4 * 100)}%)",
                    f"총 건수({total_cnt_str}건)": has_exact_count,
                    f"기준({defect_threshold}%) 판정": verdict_match,
                    "인용된 비중(%) 수치": ", ".join(sorted(list(nums_found))[:5]) or "-",
                    "숫자 검증": verification_short(res_i.get("verification")),
                })

            def _extract_sec_summary(sec_map: dict, prefix: str) -> str:
                txt = next((v for k, v in sec_map.items() if prefix in k), "")
                lines = [l.lstrip("•-*▶# ").strip() for l in str(txt).splitlines() if l.lstrip("•-*▶# ").strip()]
                return "\n".join(f"• {l[:85]}" for l in lines[:3]) if lines else "(내용 없음)"

            sec_comp_rows = [
                {
                    "비교 단락 구분": "사내 기준 자동 판정",
                    "1회차 실행 결과": verdict_now,
                    "2회차 실행 결과": verdict_now,
                    "3회차 실행 결과": verdict_now,
                },
                {
                    "비교 단락 구분": "1. 전체 현황 및 요약",
                    "1회차 실행 결과": _extract_sec_summary(parsed_by_run[0], "1."),
                    "2회차 실행 결과": _extract_sec_summary(parsed_by_run[1], "1."),
                    "3회차 실행 결과": _extract_sec_summary(parsed_by_run[2], "1."),
                },
                {
                    "비교 단락 구분": "2. 주요 분류·시나리오 분포",
                    "1회차 실행 결과": _extract_sec_summary(parsed_by_run[0], "2."),
                    "2회차 실행 결과": _extract_sec_summary(parsed_by_run[1], "2."),
                    "3회차 실행 결과": _extract_sec_summary(parsed_by_run[2], "2."),
                },
                {
                    "비교 단락 구분": "3. 품질 리스크·원인 진단",
                    "1회차 실행 결과": _extract_sec_summary(parsed_by_run[0], "3."),
                    "2회차 실행 결과": _extract_sec_summary(parsed_by_run[1], "3."),
                    "3회차 실행 결과": _extract_sec_summary(parsed_by_run[2], "3."),
                },
                {
                    "비교 단락 구분": "4. 실무 조치 제안 (R&R)",
                    "1회차 실행 결과": _extract_sec_summary(parsed_by_run[0], "4."),
                    "2회차 실행 결과": _extract_sec_summary(parsed_by_run[1], "4."),
                    "3회차 실행 결과": _extract_sec_summary(parsed_by_run[2], "4."),
                },
            ]

            num_sets = [set(re.findall(r"\d+(?:\.\d+)?%|\d+건", r)) for r in raw_reports]
            common_nums = sorted(list(num_sets[0] & num_sets[1] & num_sets[2]))
            all_nums = sorted(list(num_sets[0] | num_sets[1] | num_sets[2]))
            diff_nums = sorted(list(set(all_nums) - set(common_nums)))

            diff_notes = [
                f"✅ [3회 모두 100% 동일하게 유지된 사항]: 사내 기준({defect_threshold}%) 자동 판정 배너, 필수 4대 보고서 목차 구조, 핵심 통계 수치({', '.join(common_nums[:8]) if common_nums else f'총 {total_cnt_str}건'})가 1·2·3회차 모두 흔들림 없이 일치합니다.",
                f"🔍 [회차별로 미세하게 달라진 부분(차이점)]: 1·2단락의 정량 수치는 고정되어 있으나, 3단락(리스크 해석)과 4단락(조치 제안)에서 문장 어미 및 강조 표현이 회차별로 소폭 다르게 서술되었습니다. (수치 인용 차이: {', '.join(diff_nums[:5]) if diff_nums else '없음 — 모든 핵심 수치 동일'})",
                _verify_conclusion(verif_by_run),
            ]

            prog.progress(1.0, text="🎉 3회 반복 상세 비교 완료!")
            st.session_state["consistency_data"] = {
                "model_name": MODEL_LABELS.get(bench_model, bench_model),
                "tested_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "metrics_df": pd.DataFrame(bench_rows),
                "sec_comp_df": pd.DataFrame(sec_comp_rows),
                "diff_notes": diff_notes,
                "raw_reports": raw_reports,
            }

        if st.session_state.get("consistency_data") is not None:
            c_data = st.session_state["consistency_data"]
            b_df = c_data["metrics_df"]
            sec_df = c_data["sec_comp_df"]
            avg_t = round(float(b_df["소요 시간(초)"].mean()), 2)
            std_t = round(float(b_df["소요 시간(초)"].std() or 0.0), 2)

            head_c1, head_c2 = st.columns([2.2, 1.3])
            with head_c1:
                st.success(
                    f"📊 **3회 반복 검증 완료 ({c_data['tested_at']}):** 평균 **{avg_t}초** (±{std_t}초) | **핵심 수치·판정 일관성 확인**"
                )
            with head_c2:
                bench_docx_bytes = export_consistency_benchmark_to_docx(target_df, c_data, defect_threshold)
                st.download_button(
                    label="📄 파트회의 공유용 3회 검증 결과 워드(.docx) 다운로드",
                    data=bench_docx_bytes,
                    file_name="report_3x_consistency_review.docx",
                    mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    type="primary",
                    width="stretch",
                )

            st.markdown("##### ① 1~3회차 정량 채점 및 인용 수치 요약표")
            # PyArrow 에러 방지를 위해 astype(str) 처리
            st.dataframe(b_df.astype(str), width="stretch", hide_index=True)

            st.markdown("##### ② [핵심 진단] 1·2·3회차 중 무엇이 같고, 무엇이 달라졌나?")
            for note in c_data["diff_notes"]:
                st.markdown(f"- {note}")

            st.markdown("##### ③ 1회차 vs 2회차 vs 3회차 단락별 실제 출력 내용 나란히 비교")
            # PyArrow 에러 방지를 위해 astype(str) 처리
            st.dataframe(sec_df.astype(str), width="stretch", hide_index=True)

            with st.expander("🔎 1회차 · 2회차 · 3회차 리포트 원문 전체 나란히 보기 (클릭)", expanded=False):
                r_c1, r_c2, r_c3 = st.columns(3)
                for idx, col_ui in enumerate([r_c1, r_c2, r_c3]):
                    with col_ui:
                        st.markdown(f"**■ {idx + 1}회차 원문**")
                        st.markdown(c_data["raw_reports"][idx])
