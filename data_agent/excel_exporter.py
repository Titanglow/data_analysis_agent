# data_agent/excel_exporter.py
import io
import math
import re
from collections import Counter
import pandas as pd
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter
from openpyxl.chart import BarChart, Reference
from docx import Document
from docx.shared import Inches, Pt, RGBColor
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.enum.table import WD_TABLE_ALIGNMENT, WD_ALIGN_VERTICAL
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from datetime import datetime

from data_agent.config import DEFAULT_DEFECT_THRESHOLD, MODEL_LABELS

# 불용어(Stopwords) 목록
TOPIC_STOPWORDS = {
    "조회", "확인", "이동", "검증", "테스트", "기능", "동작", "표시", "출력", "입력",
    "선택", "클릭", "버튼", "화면", "상태", "경우", "정상", "여부", "시나리오", "항목",
    "있음", "없음", "한다", "된다", "이다", "에서", "으로", "에게", "대한", "통해",
    "후", "전", "시", "및", "등", "수", "값", "창", "란", "키", "키로", "다른", "이전",
}


def cluster_text_series_by_topic(series: pd.Series, max_groups: int = 8) -> pd.DataFrame:
    """유사 문장/제목들을 공통 키워드 기반으로 그룹핑하여 통계표를 만듭니다."""
    clean_vals = [
        re.sub(r"\s*\[[^\]]+\]", "", str(v)).strip()
        for v in series.dropna()
        if str(v).strip() not in ("-", "", "None", "nan")
    ]
    total = len(clean_vals)
    if total == 0:
        return pd.DataFrame()

    vc = pd.Series(clean_vals).value_counts()
    if len(vc) <= max_groups and vc.iloc[0] > 1:
        rows = []
        for k, cnt in vc.items():
            rows.append({
                "주제/분류 그룹": str(k),
                "건수": int(cnt),
                "비중(%)": round(cnt / total * 100, 1),
                "표시라벨": f"{cnt}건 ({cnt / total * 100:.1f}%)",
                "포함된 상세 항목": str(k),
            })
        return pd.DataFrame(rows)

    tokenized_list = []
    word_counter = Counter()
    for text in clean_vals:
        words = re.findall(r"[가-힣A-Za-z0-9]{2,}", text)
        filtered = []
        for w in words:
            w_stem = re.sub(r"(으로|에서|에게|부터|까지|이라|란|로|은|는|이|가|을|를|의|와|과|만|도)$", "", w)
            if len(w_stem) >= 2 and w_stem.lower() not in TOPIC_STOPWORDS:
                filtered.append(w_stem)
        unique_in_row = list(dict.fromkeys(filtered))
        tokenized_list.append((text, unique_in_row))
        for uw in unique_in_row:
            word_counter[uw] += 1

    repeated_keywords = [w for w, c in word_counter.most_common(15) if c >= 2]

    grouped_items = {}
    for text, tokens in tokenized_list:
        assigned_kw = None
        for kw in repeated_keywords:
            if kw in tokens or kw in text:
                assigned_kw = f"📁 [{kw}] 관련 항목"
                break
        if assigned_kw is None:
            first_word = tokens[0] if tokens else text[:10]
            assigned_kw = f"📌 기타 ({first_word} 등)" if len(repeated_keywords) >= 2 else f"📄 {text[:18]}"
        grouped_items.setdefault(assigned_kw, []).append(text)

    sorted_groups = sorted(grouped_items.items(), key=lambda x: len(x[1]), reverse=True)
    final_rows = []
    etc_items = []

    for idx, (g_name, items) in enumerate(sorted_groups):
        if idx < max_groups - 1 or len(sorted_groups) <= max_groups:
            cnt = len(items)
            sample_preview = ", ".join(items[:4]) + (f" 외 {cnt - 4}건" if cnt > 4 else "")
            final_rows.append({
                "주제/분류 그룹": g_name,
                "건수": cnt,
                "비중(%)": round(cnt / total * 100, 1),
                "표시라벨": f"{cnt}건 ({cnt / total * 100:.1f}%)",
                "포함된 상세 항목": sample_preview,
            })
        else:
            etc_items.extend(items)

    if etc_items:
        cnt = len(etc_items)
        sample_preview = ", ".join(etc_items[:4]) + (f" 외 {cnt - 4}건" if cnt > 4 else "")
        final_rows.append({
            "주제/분류 그룹": "📌 기타 단건 시나리오 묶음",
            "건수": cnt,
            "비중(%)": round(cnt / total * 100, 1),
            "표시라벨": f"{cnt}건 ({cnt / total * 100:.1f}%)",
            "포함된 상세 항목": sample_preview,
        })

    return pd.DataFrame(final_rows)


def shorten_long_label(text: str, max_len: int = 24) -> str:
    s = re.sub(r"\s*\[[^\]]+\]", "", str(text)).strip()
    s = re.sub(r"https?://[^\s/]+(?:/wiki/)?", "", s).strip()
    s = re.sub(r"^PC 브라우저에서\s*", "", s).strip()
    if len(s) <= max_len:
        return s
    return s[:max_len].rstrip() + "…"


def is_manufacturing_df(df: pd.DataFrame) -> bool:
    # 이전 any(): '생산량'이나 '불량수' 중 하나만 있어도 제조 데이터로 판정 -> 두 컬럼을 함께 쓰는 곳에서 KeyError
    cols = df.columns.tolist()
    return all(c in cols for c in ["생산량", "불량수"])


def analyze_color_cell_contexts(df: pd.DataFrame) -> pd.DataFrame:
    rows = []
    if len(df) == 0:
        return pd.DataFrame()

    id_col = next((c for c in df.columns if c.upper() in ("ID", "TC ID", "TC_ID", "TC-ID", "번호", "라인", "설비번호")), df.columns[0])
    status_col = next(
        (c for c in df.columns if any(k in c.lower() for k in ["execution", "actual", "status", "result", "결과", "판정", "상태"])),
        None,
    )

    for _, row in df.iterrows():
        row_id = str(row.get(id_col, "-")).replace("[🎨빨강강조]", "").strip()
        row_status = str(row.get(status_col, "-")).strip() if status_col else "-"

        for col in df.columns:
            val_str = str(row[col])
            color_match = re.search(r"\[(🎨[^\]]+|빈칸·🎨[^\]]+)\]", val_str)
            if color_match:
                color_tag = color_match.group(1)
                clean_val = re.sub(r"\s*\[[^\]]+\]", "", val_str).strip() or "(빈칸)"
                col_lower = col.lower()

                if any(k in col_lower for k in ["priority", "severity", "중요도", "심각도", "우선순위", "등급"]):
                    meaning = f"중요도/심각도({clean_val}) 강조 표시"
                elif any(k in col_lower for k in ["actual", "result", "status", "판정", "결과"]):
                    if any(w in clean_val.lower() for w in ["fail", "ng", "불합격", "오류", "에러"]):
                        meaning = "실행 결과 불합격(FAIL) 강조"
                    elif "not run" in clean_val.lower() or "미실행" in clean_val.lower() or clean_val == "(빈칸)":
                        meaning = "미실행(Not Run) 대기칸 강조"
                    else:
                        meaning = f"실행 결과({clean_val}) 상태 강조"
                else:
                    meaning = f"[{col}] 시각적 강조 표시"

                rows.append({
                    "식별 ID / 구분": row_id,
                    "색상 표시된 컬럼(열)": col,
                    "셀 실제 내용": clean_val[:40],
                    "감지된 색상": color_tag,
                    "자동 문맥 해석": meaning,
                })

    return pd.DataFrame(rows)


def summarize_aux_sheets(aux_sheets: dict[str, pd.DataFrame] | None) -> pd.DataFrame:
    if not aux_sheets:
        return pd.DataFrame()

    summary_rows = []
    for s_name, s_df in aux_sheets.items():
        if len(s_df) == 0:
            continue
        cols = list(s_df.columns)
        for _, r in s_df.head(25).iterrows():
            non_empty_vals = [
                re.sub(r"\s*\[🎨[^\]]+\]", "", str(r[c])).strip()
                for c in cols
                if str(r[c]).strip() not in ("-", "", "None", "nan") and not str(r[c]).startswith("[빈칸")
            ]
            if not non_empty_vals:
                continue
            key_str = non_empty_vals[0]
            val_str = " | ".join(non_empty_vals[1:]) if len(non_empty_vals) > 1 else "(단일 설명 항목)"
            summary_rows.append({
                "출처 시트명": s_name,
                "구분 / 지표명": key_str[:50],
                "상세 내용 및 설정값": val_str[:120],
            })
    return pd.DataFrame(summary_rows)


_PROMPT_META_ROWS = {"파일명", "시트명", "_polarion"}


def stat_tables_prompt_text(tables: dict[str, pd.DataFrame]) -> str:
    """
    집계표 묶음 → LLM 프롬프트 문자열.
    '전체 컬럼별 작성 현황' 표에서 파일명·시트명 같은 메타 줄을 뺌.
    12/17 서버 실측: 대화방 답에 '파일명 63건 100% 완료', '시트명 63건…'처럼 의미 없는 줄을 그대로 옮겨 적음.
    (화면·엑셀 집계표는 그대로, AI에게 넘기는 글자만 줄임)
    """
    parts = []
    for k, v in (tables or {}).items():
        t = v
        if isinstance(v, pd.DataFrame) and len(v) and len(v.columns):
            first = v.iloc[:, 0].astype(str).str.strip()
            keep = ~first.isin(_PROMPT_META_ROWS)
            if keep.any():
                t = v[keep]
        parts.append(f"■ {k}\n{table_to_prompt_text(t)}")
    return "\n\n".join(parts)


def table_to_prompt_text(df: pd.DataFrame) -> str:
    """
    LLM 프롬프트용 표 직렬화.
    이전: DataFrame.to_string() -> 열 맞춤용 공백이 절반 이상을 차지해 프롬프트가 길어지고,
          Groq(6000자 제한)·작은 ctx에서 '전체 컬럼별 작성 현황' 후반부(Actual Result/Result 미기입 등)가 잘려
          LLM이 '미기입 0건'처럼 틀린 결론을 냄.
    수정: '|' 구분 한 줄 형식(공백 패딩 없음), 셀 내 줄바꿈 제거.
    """
    if df is None or len(df) == 0:
        return "(없음)"
    clean = df.copy()
    for c in clean.columns:
        clean[c] = text_series(clean[c]).str.replace(r"[\r\n]+", " ", regex=True).str.strip()
    lines = [" | ".join(map(str, clean.columns))]
    lines += [" | ".join(row) for row in clean.astype(str).values.tolist()]
    return "\n".join(lines)


def text_series(s: pd.Series) -> pd.Series:
    """
    빈칸(NaN/None)을 ''로 바꾼 문자열 Series.
    pandas 3.x에서는 astype(str)이 결측값을 'nan' 문자열이 아니라 NaN 그대로 남겨서
    isin(["", "nan", ...]) 비교에 걸리지 않음 -> 텍스트 컬럼의 빈칸이 미기입으로 집계되지 않던 문제 방지.
    """
    return s.astype(object).where(s.notna(), "").astype(str)


# ---------------- 결과(판정) 컬럼 상태 분류 ----------------
_SYMBOL_ONLY_RE = re.compile(r"[^0-9A-Za-z가-힣ㄱ-ㅎㅏ-ㅣ]+")
# 이전: 모든 컬럼에서 'FAIL' 부분문자열을 찾음 -> 'Pass/Fail Criteria' 컬럼의 기준 문장("FAIL: ...")이
#       전부 FAIL로 집계되어, FAIL이 하나도 없는 파일도 'FAIL 17건' 등으로 판정/조회됨.
# 수정: 이름이 결과·상태·판정을 뜻하는 컬럼(기준·기대결과·절차 컬럼 제외)만 보고, 값 자체를 상태로 분류.
_RESULT_COL_INCLUDE = ("result", "status", "execution", "verdict", "결과", "판정", "상태", "실행")
_RESULT_COL_EXCLUDE = ("criteria", "expected", "기대", "기준", "procedure", "절차", "precondition", "description", "설명", "step")
RESULT_STATUS_ORDER = ["PASS", "FAIL", "미실행(Not Run)", "N/A", "Blocked/보류", "미기입(빈칸)", "오기 의심(-·특수문자·한 글자)", "기타(서술형 등)"]
SUSPECT_STATUS = "오기 의심(-·특수문자·한 글자)"


def find_result_columns(df: pd.DataFrame) -> list:
    out = []
    for c in df.columns:
        n = str(c).lower()
        if any(k in n for k in _RESULT_COL_INCLUDE) and not any(k in n for k in _RESULT_COL_EXCLUDE):
            out.append(c)
    return out


def classify_result_value(v) -> str:
    s = "" if v is None else str(v).strip()
    if s.lower() in ("", "nan", "none", "<na>", "nat", "(빈칸)") or s.startswith("[빈칸"):
        return "미기입(빈칸)"
    u = re.sub(r"\s*\[[^\]]+\]", "", s).strip().upper()  # [🎨빨강강조] 같은 태그 제거
    if not u:
        return "미기입(빈칸)"
    # '-'·'.'·'?' 등 특수문자만 쓴 값은 빈칸이 아니라 오기(잘못 적음) 의심 -> 별도 이슈 (사용자 기준)
    if _SYMBOL_ONLY_RE.fullmatch(u):
        return SUSPECT_STATUS
    if u in ("N/A", "NA", "해당없음", "해당 없음"):
        return "N/A"
    if re.fullmatch(r"(NOT\s*RUN|NOT\s*TESTED|NOT\s*EXECUTED|NT|미실행|미수행)", u):
        return "미실행(Not Run)"
    if re.fullmatch(r"(FAIL(ED)?|NG|F|X|불합격|실패)", u) or re.match(r"FAIL(ED)?\b", u):
        return "FAIL"
    if re.fullmatch(r"(PASS(ED)?|OK|P|O|합격|성공)", u) or re.match(r"PASS(ED)?\b", u):
        return "PASS"
    if re.fullmatch(r"(BLOCK(ED)?|보류|차단)", u):
        return "Blocked/보류"
    if len(u) == 1 and not u.isdigit():
        return SUSPECT_STATUS  # 결과 칸에 P/F/O/X가 아닌 한 글자(a, ㅁ 등)
    return "기타(서술형 등)"


# 실행해야만 채워지는 칸(실제 결과·결함 ID·수행자·실행일 등). 결과가 미실행(Not Run)인 행에서는 비어 있는 게 정상.
_EXEC_FIELD_KEYS = ("actual", "defect", "tester", "executed", "execution date", "run date", "bug id",
                    "실제", "결함", "수행자", "테스터", "실행자", "실행일", "수행일")
# N/A는 '불필요·해당없음·원복' 등을 의도적으로 기재한 값이므로 미기입(결함)으로 세지 않음 (사용자 기준)
# '-'는 빈칸이 아니라 '오기 의심'으로 따로 집계 (suspect_value_mask)
_BLANK_TOKENS = ["", "NAN", "NONE", "<NA>", "(빈칸)"]
_NOT_SUSPECT_TOKENS = {"", "NAN", "NONE", "<NA>", "NAT", "(빈칸)", "N/A", "NA"}


def suspect_value_mask(s: pd.Series) -> pd.Series:
    """
    오기(잘못 적음) 의심 값: 내용이 아닌데 칸을 채운 경우 -> 미기입과 구분해 이슈로 집계 (사용자 기준 2026-12-09)
      1) '-', '.', '?', '/', '**' 처럼 특수문자만 쓴 값
      2) 한 글자만 쓴 값 (예: 'a', 'e', 'ㅁ', '1') - Description·절차·실행결과·Tester 등 모든 글자 칸 대상
         (사용자 기준: 이런 칸은 TC 진행이 불가하므로 Jira task 대상 이슈)
         단, Priority 'A'·커버리지 'O'·Step '1'처럼 원래 1~2글자 코드를 쓰는 컬럼(다른 값들의 중앙 길이 2자 이하)과
         숫자형 컬럼(생산량 등)은 제외
    """
    if pd.api.types.is_numeric_dtype(s) or pd.api.types.is_bool_dtype(s):
        return pd.Series(False, index=s.index)
    t = text_series(s).str.strip()
    t = t.str.replace(r"\s*\[[^\]]+\]", "", regex=True).str.strip()  # [🎨빨강강조] 태그 제거
    up = t.str.upper()
    filled = ~up.isin(_NOT_SUSPECT_TOKENS) & ~t.str.startswith("[빈칸")
    symbol_only = filled & t.str.fullmatch(_SYMBOL_ONLY_RE.pattern).fillna(False)
    single = filled & ~symbol_only & t.str.len().eq(1)
    base = t[filled & ~symbol_only]
    textish = len(base) > 0 and float(base.str.len().median()) > 2  # 코드형(대부분 1~2글자) 컬럼이 아니면 대상
    return (symbol_only | (single & textish)).astype(bool)


def find_exec_field_columns(df: pd.DataFrame) -> list:
    return [c for c in df.columns if any(k in str(c).lower() for k in _EXEC_FIELD_KEYS)]


def notrun_row_mask(df: pd.DataFrame) -> pd.Series:
    """결과(판정) 컬럼 중 하나라도 '미실행(Not Run)'인 행"""
    mask = pd.Series(False, index=df.index)
    for c in find_result_columns(df):
        mask |= df[c].map(classify_result_value).eq("미실행(Not Run)")
    return mask


def exempt_mask_for_column(df: pd.DataFrame, col, notrun_mask: pd.Series, exec_cols: set) -> pd.Series:
    """
    이 컬럼에서 비어 있거나 '-'여도 결함이 아닌 행: 미실행(Not Run) 행의 실행결과 칸만 (사용자 결정 2026-12-08)
    PASS·N/A 행의 Defect ID 공란도 이슈로 봄 (사용자 기준 2026-12-09: 모든 칸 공란·한 글자는 Jira task 대상)
    """
    if col in exec_cols:
        return notrun_mask.copy()
    return pd.Series(False, index=df.index)


def column_applicable_mask(df: pd.DataFrame, col) -> pd.Series:
    """
    여러 시트(또는 여러 파일)를 합친 표에서, 이 컬럼이 원래 있던 시트의 행만 True.
    이전: 요구사항(18)+테스트케이스(44)+RTM(18) 시트를 합치면 테스트케이스에만 있는 Inputdata 칸이
          다른 시트 36행에서도 '빈칸'으로 세어져 미기입이 부풀려짐(37건 -> 73건).
    시트별 원래 컬럼 목록(df.attrs['sheet_columns'])이 있으면 그것을 쓰고,
    없으면(여러 파일 통합 등) 그 시트(파일)에서 이 컬럼이 전부 비어 있을 때 '원래 없던 칸'으로 봄.
    """
    full = pd.Series(True, index=df.index)
    keys = [k for k in ("파일명", "시트명") if k in df.columns]
    if not keys or col in keys or len(df) == 0:
        return full
    group = df[keys].astype(str).agg(" | ".join, axis=1)
    if group.nunique() <= 1:
        return full
    has_value = (~_blank_mask(df[col])).groupby(group).transform("any").astype(bool)
    sheet_cols = df.attrs.get("sheet_columns") or {}
    if sheet_cols and "시트명" in df.columns:
        known = df["시트명"].astype(str).map(lambda s: s in sheet_cols)
        declared = df["시트명"].astype(str).map(lambda s: col in sheet_cols.get(s, ()))
        return (declared & known) | (has_value & ~known)
    return has_value


def _blank_mask(s: pd.Series) -> pd.Series:
    u = text_series(s).str.strip().str.upper()
    return u.isin(_BLANK_TOKENS) | u.str.startswith("[빈칸")


def _detect_id_col(df: pd.DataFrame):
    return next((c for c in df.columns if str(c).upper() in ("ID", "TC ID", "TC_ID", "TC-ID", "번호")), None)


def _compact_ids(ids: list[str]) -> str:
    """TC-001, TC-002, TC-003, TC-007 -> "TC-001 ~ TC-003, TC-007" (번호가 이어지는 구간만 묶음)"""
    out, run = [], []

    def _split(x):
        m = re.match(r"^(.*?)(\d+)$", x)
        return (m.group(1), int(m.group(2)), len(m.group(2))) if m else (x, None, 0)

    def _flush():
        if not run:
            return
        out.append(run[0] if len(run) < 3 else f"{run[0]} ~ {run[-1]}")
        if len(run) == 2:
            out.append(run[1])

    prev = None
    for x in ids:
        cur = _split(x)
        if prev and cur[1] is not None and prev[1] is not None and cur[0] == prev[0] and cur[1] == prev[1] + 1:
            run.append(x)
        else:
            _flush()
            run = [x]
        prev = cur
    _flush()
    return ", ".join(out)


def missing_id_table(df: pd.DataFrame) -> list[dict]:
    """
    컬럼별 미기입·오기 의심 TC ID 명단 (집계표와 같은 기준: 미실행 행 실행결과 칸·다른 시트 칸 제외).
    12/17 대화방 실측: 명단이 프롬프트에 없어서 llama3.1이 'Precondition TC-051~TC-067'처럼 ID를 지어냄 -> 코드로 전달
    """
    id_col = _detect_id_col(df)
    if id_col is None:
        return []
    result_cols = set(find_result_columns(df))
    notrun = notrun_row_mask(df)
    exec_cols = set(find_exec_field_columns(df))
    rows = []
    for col in df.columns:
        if col == id_col or str(col) in ("파일명", "시트명", "_polarion"):
            continue
        blank = _blank_mask(df[col])
        susp = suspect_value_mask(df[col]) if col not in result_cols else df[col].map(classify_result_value).eq(SUSPECT_STATUS)
        keep = ~exempt_mask_for_column(df, col, notrun, exec_cols) & column_applicable_mask(df, col)
        b_ids = df.loc[blank & keep, id_col].astype(str).tolist()
        s_ids = df.loc[susp & keep & ~blank, id_col].astype(str).tolist()
        if b_ids or s_ids:
            rows.append({"col": str(col), "blank_ids": b_ids, "suspect_ids": s_ids})
    return rows


def missing_id_text(df: pd.DataFrame, max_ids: int = 80) -> str:
    """프롬프트·코드 답변용 명단 문자열 (컬럼당 한 줄, 연속 번호는 ~로 묶음)"""
    lines = []
    for r in missing_id_table(df):
        for key, label in (("blank_ids", "미기입"), ("suspect_ids", "오기 의심")):
            ids = r[key]
            if not ids:
                continue
            more = f" 외 {len(ids) - max_ids}건" if len(ids) > max_ids else ""
            lines.append(f"- {r['col']} {label} {len(ids)}건: {_compact_ids(ids[:max_ids])}{more}")
    return "\n".join(lines) if lines else "- 미기입·오기 의심 0건 (전 컬럼)"


def summarize_result_status(df: pd.DataFrame, max_ids: int = 20) -> pd.DataFrame:
    """결과 컬럼별 PASS/FAIL/미실행/N/A/미기입 건수를 0건까지 명시적으로 집계 (LLM이 '없다'를 정확히 말하도록)"""
    rows = []
    id_col = _detect_id_col(df)
    total = len(df)
    for col in find_result_columns(df):
        cls = df[col].map(classify_result_value)
        vc = cls.value_counts()
        row = {"결과 컬럼": col, "전체 행 수": total}
        for k in RESULT_STATUS_ORDER:
            row[f"{k}(건)"] = int(vc.get(k, 0))
        if id_col is not None:
            fail_ids = df.loc[cls == "FAIL", id_col].astype(str).tolist()
            row["FAIL 해당 ID"] = ", ".join(fail_ids[:max_ids]) + (f" 외 {len(fail_ids) - max_ids}건" if len(fail_ids) > max_ids else "") if fail_ids else "없음"
        rows.append(row)
    return pd.DataFrame(rows)


def evaluate_threshold_verdict(df: pd.DataFrame, threshold: float = DEFAULT_DEFECT_THRESHOLD) -> str:
    cols = df.columns.tolist()
    result_cols = set(find_result_columns(df))

    if is_manufacturing_df(df):
        try:
            p_sum = df["생산량"].sum()
            d_sum = df["불량수"].sum()
            rate = (d_sum / p_sum * 100) if p_sum > 0 else 0.0
            if rate > threshold:
                return f"🚨 [확인 필요] 공정 전체 불량률({rate:.2f}%)이 관리 기준({threshold}%)을 초과했습니다."
            return f"✅ [이상 없음] 공정 전체 불량률({rate:.2f}%)이 관리 기준({threshold}%) 이내로 양호합니다."
        except Exception:
            pass

    issue_msgs = []
    notrun_mask = notrun_row_mask(df)
    exec_cols = set(find_exec_field_columns(df))
    excluded_by_notrun = 0
    for col in cols:
        if str(col).lower() in ("_polarion", "id", "tc id", "번호", "시트명", "파일명"):
            continue

        s_col = text_series(df[col]).str.strip().str.upper()
        blank = _blank_mask(df[col])
        suspect = suspect_value_mask(df[col]) if col not in result_cols else df[col].map(classify_result_value).eq(SUSPECT_STATUS)
        # 미실행 행의 실행결과 칸(Actual Result·Defect ID·Tester 등)은 비어 있거나 '-'여도 정상 -> 제외
        exempt = exempt_mask_for_column(df, col, notrun_mask, exec_cols)
        applicable = column_applicable_mask(df, col)  # 이 컬럼이 없던 시트의 행은 미기입으로 세지 않음
        excluded_by_notrun += int(((blank | suspect) & exempt & applicable).sum())
        blank = blank & ~exempt & applicable
        suspect = suspect & ~exempt & applicable
        empty_count = int(blank.sum())
        suspect_count = int(suspect.sum())
        red_count = int((s_col.str.contains("빨강") & applicable).sum())  # 셀 배경색 강조 태그
        if col in result_cols:
            cls = df[col].map(classify_result_value)
            notrun_count = int((cls == "미실행(Not Run)").sum())
            fail_count = int((cls == "FAIL").sum())
        else:
            # 결과 컬럼이 아닌 서술형 컬럼(기준·절차 등)의 'FAIL' 단어는 판정으로 세지 않음
            notrun_count = 0
            fail_count = 0

        total_defect = empty_count + suspect_count + notrun_count + fail_count + red_count
        base_rows = int(applicable.sum())
        defect_rate = (total_defect / base_rows * 100) if base_rows > 0 else 0.0

        if defect_rate > threshold:
            types = []
            if empty_count > 0: types.append(f"미기입 {empty_count}건")
            if suspect_count > 0: types.append(f"오기 의심 {suspect_count}건")
            if notrun_count > 0: types.append(f"미실행 {notrun_count}건")
            if fail_count > 0: types.append(f"FAIL {fail_count}건")
            if red_count > 0: types.append(f"빨강강조 {red_count}건")
            issue_msgs.append(f"[{col}] {'/'.join(types)}({defect_rate:.1f}%)")

    note = f" (미실행 행의 실행결과 칸 공란·'-' {excluded_by_notrun}칸은 미기입에서 제외)" if excluded_by_notrun else ""
    if issue_msgs:
        return f"🚨 [확인 필요 — 사내 기준({threshold}%) 초과] 기준 초과 항목 감지: " + ", ".join(issue_msgs[:4]) + note
    return f"✅ [이상 없음 — 모든 항목 사내 기준({threshold}%) 충족] 미기입·오기 의심 및 주의 항목이 허용 범위 내에 있습니다." + note


def build_korean_stat_tables(df: pd.DataFrame, aux_sheets: dict[str, pd.DataFrame] | None = None, threshold: float = DEFAULT_DEFECT_THRESHOLD) -> dict[str, pd.DataFrame]:
    tables = {}
    if len(df) == 0:
        return tables

    all_cols = df.columns.tolist()
    num_cols = df.select_dtypes(include=["number"]).columns.tolist()
    total_cnt = len(df)

    aux_df = summarize_aux_sheets(aux_sheets)
    if len(aux_df) > 0:
        tables["1. 보조 시트 핵심 내용 요약"] = aux_df

    result_status_df = summarize_result_status(df)
    if len(result_status_df) > 0:
        tables[f"{len(tables) + 1}. 결과(판정) 컬럼 상태 집계 (PASS·FAIL·미실행·N/A·미기입 구분, 0건 포함)"] = result_status_df
    elif not is_manufacturing_df(df) and any(
        k in str(c).lower() for c in df.columns
        for k in ("procedure", "precondition", "pre-condition", "test step", "expected", "criteria", "tc id", "priority", "절차", "기대결과")
    ):
        # TC 절차서처럼 결과(PASS/FAIL) 칸이 없는 파일: 'FAIL 0건'으로 오해하지 않도록 판정 불가임을 명시
        # (제조 데이터·워드 문서 등 TC가 아닌 데이터에는 붙이지 않음)
        tables[f"{len(tables) + 1}. 결과(판정) 컬럼 확인"] = pd.DataFrame([{
            "항목": "결과(판정) 컬럼",
            "상태": "없음",
            "의미": "PASS/FAIL·미실행 결과 칸이 없는 파일(예: TC 절차서)이므로 FAIL 여부는 판정할 수 없음. 미기입 현황과 항목별 분포로 분석.",
        }])

    col_status_rows = []
    notrun_mask = notrun_row_mask(df)
    exec_cols = set(find_exec_field_columns(df))
    result_status_cols = set(find_result_columns(df))
    for col in all_cols:
        series_str = text_series(df[col]).str.strip()
        blank = series_str.isin(["", "None", "nan", "<NA>", "(빈칸)"]) | series_str.str.startswith("[빈칸")  # N/A는 의도적 기재 -> 미기재 아님
        suspect = suspect_value_mask(df[col])
        if col in result_status_cols:
            suspect = df[col].map(classify_result_value).eq(SUSPECT_STATUS)
        na_cnt = int(series_str.str.upper().isin(["N/A", "NA"]).sum())
        exempt = exempt_mask_for_column(df, col, notrun_mask, exec_cols)
        applicable = column_applicable_mask(df, col)
        other_sheet_cnt = int((~applicable).sum())  # 이 컬럼이 없는 다른 시트의 행 (미기입 아님)
        notrun_blank_cnt = int(((blank | suspect) & exempt & applicable).sum())
        blank = blank & ~exempt & applicable
        suspect = suspect & ~exempt & applicable
        empty_cnt = int(blank.sum())
        suspect_cnt = int(suspect.sum())
        col_total = total_cnt - other_sheet_cnt
        filled_cnt = col_total - empty_cnt - suspect_cnt - notrun_blank_cnt
        need_cnt = col_total - notrun_blank_cnt  # 채워져 있어야 하는 행 수(미실행·다른 시트 행 제외)
        fill_rate_str = f"{(filled_cnt / need_cnt * 100):.1f}%" if need_cnt > 0 else "해당없음(채울 행 없음)"
        color_cnt = int(series_str.str.contains("배경|빨강|초록|노랑|주황|파랑", regex=True).sum())

        valid_vals = series_str[applicable & ~(blank | suspect | series_str.isin(["-", "", "None", "nan"]))]

        # [에러수정 1] IndexError 방어: 유효한 값이 하나도 없을 때 에러가 나지 않도록 방어 코드 추가
        if not valid_vals.empty:
            mode_vals = valid_vals.mode()
            top_val = mode_vals.iloc[0] if not mode_vals.empty else "-"
        else:
            top_val = "-"

        if len(str(top_val)) > 32:
            top_val = str(top_val)[:32] + "..."

        col_status_rows.append({
            "컬럼(항목)명": col,
            "전체 행 수": total_cnt,
            "대상 행 수(건, 이 컬럼이 있는 시트)": col_total,
            "기재 완료(건)": filled_cnt,
            "미기재/빈칸(건)": empty_cnt,
            "오기 의심(건, '-'·특수문자·한 글자)": suspect_cnt,
            "미실행으로 인한 공란(건)": notrun_blank_cnt,
            "N/A 기재(건, 결함 아님)": na_cnt,
            "데이터 작성률(%)": fill_rate_str,
            "색상강조 표시(건)": color_cnt,
            "고유값 종류(종)": int(valid_vals.nunique()),
            "최다 빈도 내용": top_val,
        })
    tables[f"{len(tables) + 1}. 전체 컬럼별 데이터 작성 현황 및 통계"] = pd.DataFrame(col_status_rows)

    title_col = next((c for c in all_cols if any(k in c.lower() for k in ["title", "제목", "타이틀", "시나리오", "기능명", "항목명"])), None)
    if title_col:
        topic_df = cluster_text_series_by_topic(df[title_col], max_groups=10)
        if len(topic_df) > 0:
            tables[f"{len(tables) + 1}. [{title_col}] 유사 주제별 자동 그룹핑 집계"] = topic_df[
                ["주제/분류 그룹", "건수", "비중(%)", "포함된 상세 항목"]
            ]

    color_ctx_df = analyze_color_cell_contexts(df)
    if len(color_ctx_df) > 0:
        tables[f"{len(tables) + 1}. 셀 배경색(강조 표시) 문맥 분석"] = color_ctx_df

    cat_candidates = [
        c for c in all_cols
        if any(k in c.lower() for k in ["category", "priority", "severity", "precondition", "status", "actual", "불량유형", "시간대", "분류", "카테고리", "우선순위", "중요도", "심각도"])
           and c != title_col
    ]
    # 여러 시트를 합친 경우 행이 많은(주 시트) 분류 컬럼부터: 요구사항 시트의 카테고리·우선순위에 밀려 TC의 Priority가 빠지지 않게
    cat_candidates.sort(key=lambda c: -int(column_applicable_mask(df, c).sum()))
    for c_col in cat_candidates[:4]:
        # [에러수정 2] TypeError 방어: apply 안의 함수가 무조건 문자열(str)만 받도록 이중 안전장치(str(x)) 추가
        c_app = column_applicable_mask(df, c_col)  # 이 컬럼이 없는 시트의 행(nan)은 분포에서 제외
        clean_s = df.loc[c_app, c_col].astype(str).apply(lambda x: re.sub(r"\s*\[[^\]]+\]", "", str(x)).strip())
        c_total = int(c_app.sum())

        if clean_s.nunique() > 12 and len(df) >= 10:
            grp_df = cluster_text_series_by_topic(clean_s, max_groups=8)
            if len(grp_df) > 0:
                tables[f"{len(tables) + 1}. [{c_col}] 유형별 요약 집계"] = grp_df[
                    ["주제/분류 그룹", "건수", "비중(%)", "포함된 상세 항목"]
                ]
        else:
            vc = clean_s.value_counts()
            c_rows = []
            for val_name, cnt in vc.head(12).items():
                share = (cnt / c_total * 100) if c_total > 0 else 0.0
                c_rows.append({
                    f"[{c_col}] 구분": val_name,
                    "건수(건)": int(cnt),
                    "비중(%)": f"{share:.1f}%",
                })
            if c_rows:
                tables[f"{len(tables) + 1}. [{c_col}] 항목별 분포 집계"] = pd.DataFrame(c_rows)

    if num_cols:
        stat_rows = []
        for col in num_cols:
            s = df[col].dropna()
            if len(s) == 0:
                continue
            stat_rows.append({
                "수치 항목명": col,
                "데이터 건수": int(len(s)),
                "합계": round(float(s.sum()), 2),
                "평균": round(float(s.mean()), 2),
                "최솟값": round(float(s.min()), 2),
                "중앙값(50%)": round(float(s.median()), 2),
                "최댓값": round(float(s.max()), 2),
            })
        if stat_rows:
            tables[f"{len(tables) + 1}. 수치 항목별 기초 통계 요약"] = pd.DataFrame(stat_rows)

    tables.update(_tc_quality_tables(df, start_no=len(tables) + 1))
    return tables


def key_issue_facts(tables: dict[str, pd.DataFrame], top_n: int = 3) -> str:
    """
    LLM이 그대로 옮겨 쓸 핵심 숫자 한 줄.
    소형 모델(llama3.1 8B)이 기준 이내(✅) 판정을 보고 '미기입 0건'이라고 지어내는 문제가 있어,
    미기입·오기 의심 상위 컬럼과 품질 점검 건수를 미리 계산해 문장으로 넣어 줌.
    """
    parts = []
    status = next((v for k, v in tables.items() if "전체 컬럼별 데이터 작성 현황" in k), None)
    if status is not None and len(status) > 0:
        blank_col = "미기재/빈칸(건)"
        susp_col = next((c for c in status.columns if str(c).startswith("오기 의심")), None)
        base_col = next((c for c in status.columns if str(c).startswith("대상 행 수")), "전체 행 수")

        def _top(col, label):
            if col is None or col not in status.columns:
                return f"{label} 0건"
            cols = ["컬럼(항목)명", col] + ([base_col] if base_col in status.columns else [])
            s = status[cols].copy()
            s = s[s[col].astype(int) > 0].sort_values(col, ascending=False).head(top_n)
            if len(s) == 0:
                return f"{label} 0건(전 컬럼)"
            items = []
            for _, r in s.iterrows():
                base = int(r[base_col]) if base_col in s.columns else 0
                items.append(f"{r['컬럼(항목)명']} {int(r[col])}건({int(r[col]) / base * 100:.1f}%)" if base else f"{r['컬럼(항목)명']} {int(r[col])}건")
            return f"{label} 상위: " + ", ".join(items)

        parts.append(_top(blank_col, "미기입"))
        parts.append(_top(susp_col, "오기 의심"))
    issue_types = []
    if status is not None and len(status) > 0:
        if "미기재/빈칸(건)" in status.columns and status["미기재/빈칸(건)"].astype(int).sum() > 0:
            issue_types.append("미기입")
        if susp_col and status[susp_col].astype(int).sum() > 0:
            issue_types.append("오기 의심")
    for k in tables:
        m = re.search(r"TC 품질 점검① .*?\((\d+)건\)", k)
        if m:
            parts.append(f"기대결과 누락 TC {m.group(1)}건")
            if int(m.group(1)) > 0:
                issue_types.append("기대결과 누락")
        m = re.search(r"TC 품질 점검② 중복 의심 TC \((\d+)묶음", k)
        if m:
            parts.append(f"중복 의심 {m.group(1)}묶음")
            if int(m.group(1)) > 0:
                issue_types.append("중복 의심")
    dist_cols = [m.group(1) for k in tables for m in [re.search(r"\[(.+?)\] (?:항목별 분포|유형별 요약) 집계", k)] if m]
    parts.append("분류 분포 표: " + (", ".join(dist_cols) if dist_cols else "없음"))
    parts.append("근본 대책 대상 유형: " + (", ".join(issue_types) if issue_types else "없음"))
    return " / ".join(parts)


TC_QUALITY_TABLE_MAX_ROWS = 30  # 화면·엑셀·프롬프트 길이 보호용 (전체 건수는 제목에 표시)


def _tc_quality_tables(df: pd.DataFrame, start_no: int) -> dict[str, pd.DataFrame]:
    """TC 내용 품질 점검(규칙·중복). 절차/기대결과 컬럼이 있는 TC 파일에만 붙임 (제조 데이터 등은 제외)"""
    from data_agent.tc_quality import find_duplicate_tcs, find_steps_without_expected, is_tc_like  # 순환 import 방지

    out = {}
    if is_manufacturing_df(df) or not is_tc_like(df):
        return out
    try:
        miss = find_steps_without_expected(df)
        n = len(miss)
        title = f"{start_no}. TC 품질 점검① 절차는 있는데 기대결과가 비었거나 오기인 TC ({n}건)"
        if n == 0:
            msg = "해당 없음 (0건)" if _has_separate_expected(df) else "절차·기대결과 별도 컬럼 없음 (통합 양식) → 점검 생략"
            out[title] = pd.DataFrame([{"결과": msg}])
        else:
            out[title] = miss.head(TC_QUALITY_TABLE_MAX_ROWS)
        dup, method = find_duplicate_tcs(df)
        n_dup = len(dup)
        title2 = f"{start_no + 1}. TC 품질 점검② 중복 의심 TC ({n_dup}묶음, 방식: {method})"
        out[title2] = dup.head(TC_QUALITY_TABLE_MAX_ROWS) if n_dup else pd.DataFrame([{"결과": "중복 의심 없음 (0건)"}])
    except Exception as e:  # 품질 점검 실패가 기본 집계를 막지 않도록
        out[f"{start_no}. TC 품질 점검"] = pd.DataFrame([{"결과": f"점검 중 오류로 생략: {e}"}])
    return out


def _has_separate_expected(df: pd.DataFrame) -> bool:
    from data_agent.tc_quality import _pair_step_expected
    return bool(_pair_step_expected(df))


def _format_section_text_for_excel(text: str) -> str:
    if not text or not text.strip():
        return ""
    cleaned = text.replace("**", "").replace("\r\n", "\n").replace("\r", "\n")
    cleaned = re.sub(
        r"(?:^|\n|\s+)(?:[-*•]\s*)?(즉시\s*조치|근본\s*대책|중장기\s*대책|기대\s*효과|설비\(Machine\)|작업자/교대\(Man\)|자재\(Material\)|공정조건\(Method\))",
        r"\n▶ \1",
        cleaned,
    )
    cleaned = re.sub(r"(?:^|\n|\s+)(?:[-*•]\s*)?(\[(?:생산|설비|품질|정량|개발|검증|QA|담당)[^\]]*\])", r"\n  • \1", cleaned)

    formatted_lines = []
    for raw_line in cleaned.splitlines():
        # 모델이 소제목을 '#### 미기입·오기 의심 점검'처럼 쓰면 엑셀·워드·3회 비교표에 '####'가 그대로 보였음
        line = re.sub(r"^#{1,6}\s*", "", raw_line.strip())
        if not line or re.match(r"^[-*•▪▶\s]+$", line):
            continue
        if re.match(r"^\|?[\s\-:|]+\|?$", line):
            continue
        if line.startswith("|") and line.endswith("|"):
            cells = [c.strip() for c in line.strip("|").split("|") if c.strip()]
            if cells:
                line = " ▪ " + " | ".join(cells)
            else:
                continue
        elif line.startswith("- ") or line.startswith("* "):
            body = line[2:].strip()
            if not body:
                continue
            line = "• " + body
        formatted_lines.append(line)
    return "\n".join(formatted_lines).strip()


def parse_report_into_sections(report_text: str) -> list[dict[str, str]]:
    if not report_text or not report_text.strip():
        return [{"구분 항목": "분석 리포트", "상세 분석 내용": "내용 없음"}]

    cleaned_lines = []
    model_info = ""
    status_banner = ""
    verify_lines = []  # 숫자 검증 노드가 리포트 끝에 붙인 보정·경고 문구 -> 별도 행으로

    for raw_line in report_text.splitlines():
        line = raw_line.strip()
        if not line or re.match(r"^[-*•▪▶>\s]+$", line):
            continue
        if line.startswith(">") and "숫자 검증" in line:
            verify_lines.append(line.lstrip("> ").replace("**", ""))
            continue
        if line.startswith("*(연결 모델:") or line.startswith("*(로컬 모델:"):
            model_info = line.strip("*() ")
            continue
        if "확인 필요" in line or "이상 없음" in line or "점검 안내" in line:
            status_banner = line.lstrip("> ").replace("**", "")
            continue
        cleaned_lines.append(line)

    sections = []
    if model_info:
        sections.append({"구분 항목": "구동 AI 엔진 상세", "상세 분석 내용": model_info})
    if status_banner:
        sections.append({"구분 항목": "자동 기준 판정 요약", "상세 분석 내용": status_banner})

    current_title = "핵심 분석 요약"
    current_body = []

    for line in cleaned_lines:
        header_match = re.match(r"^(?:#+\s*)?(\d+\.\s*.+)$", line)
        if header_match:
            if current_body:
                formatted_body = _format_section_text_for_excel("\n".join(current_body))
                if formatted_body:
                    sections.append({"구분 항목": current_title, "상세 분석 내용": formatted_body})
                current_body = []
            current_title = header_match.group(1).replace("**", "").strip()
        elif line.startswith("### "):
            if current_body:
                formatted_body = _format_section_text_for_excel("\n".join(current_body))
                if formatted_body:
                    sections.append({"구분 항목": current_title, "상세 분석 내용": formatted_body})
                current_body = []
            current_title = line.replace("### ", "").replace("**", "").strip()
        else:
            current_body.append(line)

    if current_body:
        formatted_body = _format_section_text_for_excel("\n".join(current_body))
        if formatted_body:
            sections.append({"구분 항목": current_title, "상세 분석 내용": formatted_body})
    if verify_lines:
        sections.append({"구분 항목": "숫자 검증 (AI 리포트 숫자 자동 대조)", "상세 분석 내용": "\n".join(verify_lines)})
    return sections


def _style_worksheet(ws):
    header_fill = PatternFill(start_color="059669", end_color="059669", fill_type="solid")
    sub_title_fill = PatternFill(start_color="E6F4EA", end_color="E6F4EA", fill_type="solid")
    key_col_fill = PatternFill(start_color="F9FAFB", end_color="F9FAFB", fill_type="solid")
    alert_fill = PatternFill(start_color="FEF2F2", end_color="FEF2F2", fill_type="solid")
    header_font = Font(name="맑은 고딕", size=10, bold=True, color="FFFFFF")
    title_font = Font(name="맑은 고딕", size=11, bold=True, color="047857")
    bold_body_font = Font(name="맑은 고딕", size=10, bold=True, color="111827")
    body_font = Font(name="맑은 고딕", size=10, color="1F2937")
    thin_border = Border(
        left=Side(style="thin", color="D1D5DB"),
        right=Side(style="thin", color="D1D5DB"),
        top=Side(style="thin", color="D1D5DB"),
        bottom=Side(style="thin", color="D1D5DB"),
    )

    col_widths = {}
    for col in ws.columns:
        max_len = 0
        col_idx = col[0].column
        col_letter = get_column_letter(col_idx)
        for cell in col:
            val = str(cell.value or "")
            for line in val.splitlines():
                char_len = sum(2 if ord(c) > 127 else 1 for c in line)
                if char_len > max_len:
                    max_len = char_len
        width = max(min(max_len + 5, 65), 16)
        ws.column_dimensions[col_letter].width = width
        col_widths[col_idx] = width

    for row in ws.iter_rows():
        max_visual_lines = 1
        for cell in row:
            if cell.value is not None and str(cell.value).strip() != "":
                val_str = str(cell.value)
                c_width = max(col_widths.get(cell.column, 30) - 4, 20)

                visual_lines = 0
                for line in val_str.splitlines():
                    line_char_len = sum(2 if ord(c) > 127 else 1 for c in line)
                    visual_lines += max(1, math.ceil(line_char_len / c_width))
                if visual_lines > max_visual_lines:
                    max_visual_lines = visual_lines

                if val_str.startswith("■"):
                    cell.font = title_font
                    cell.fill = sub_title_fill
                    cell.alignment = Alignment(vertical="center", horizontal="left", wrap_text=True)
                elif cell.row == 1 or (cell.offset(row=-1).value and str(cell.offset(row=-1).value).startswith("■")):
                    cell.font = header_font
                    cell.fill = header_fill
                    cell.alignment = Alignment(vertical="center", horizontal="center", wrap_text=True)
                    cell.border = thin_border
                else:
                    if cell.column == 1:
                        cell.font = bold_body_font
                        cell.fill = key_col_fill
                        cell.alignment = Alignment(vertical="center", horizontal="left", wrap_text=True)
                    else:
                        cell.font = body_font
                        cell.alignment = Alignment(vertical="top", horizontal="left", wrap_text=True)
                        if "빨강" in val_str or "FAIL" in val_str:
                            cell.fill = alert_fill
                    cell.border = thin_border

        if max_visual_lines > 1:
            ws.row_dimensions[row[0].row].height = min(max_visual_lines * 19 + 12, 380)
        else:
            ws.row_dimensions[row[0].row].height = 26


def _write_stat_tables_and_chart_to_sheet(
        writer,
        df: pd.DataFrame,
        aux_sheets: dict[str, pd.DataFrame] | None = None,
        sheet_name: str = "2_시트통합요약_및_핵심집계",
        threshold: float = DEFAULT_DEFECT_THRESHOLD,
):
    # 이전: 기준값을 넘기지 않아 엑셀 집계 시트가 화면과 다른 기본 기준값으로 계산됐음
    tables = build_korean_stat_tables(df, aux_sheets=aux_sheets, threshold=threshold)
    ws = writer.book.create_sheet(title=sheet_name)

    current_row = 1
    chart_target_coords = None

    for title, t_df in tables.items():
        ws.cell(row=current_row, column=1, value=f"■ {title}")
        current_row += 1

        header_row = current_row
        for col_idx, col_name in enumerate(t_df.columns, start=1):
            ws.cell(row=current_row, column=col_idx, value=col_name)
        current_row += 1

        for _, row_data in t_df.iterrows():
            for col_idx, val in enumerate(row_data, start=1):
                ws.cell(row=current_row, column=col_idx, value=val)
            current_row += 1

        end_row = current_row - 1
        if any(k in title for k in ["그룹핑", "라인별", "분포", "판정"]) and chart_target_coords is None:
            chart_target_coords = (header_row, end_row, title)

        current_row += 2

    _style_worksheet(ws)

    if chart_target_coords is not None:
        h_row, e_row, c_title = chart_target_coords
        if e_row > h_row:
            chart = BarChart()
            chart.type = "col"
            chart.style = 10
            chart.title = f"[핵심 집계 차트] {c_title}"
            chart.y_axis.title = "건수"
            chart.x_axis.title = "그룹 / 항목"
            chart.width = 16
            chart.height = 10

            val_col = 2
            for c_idx in range(2, 6):
                h_val = str(ws.cell(row=h_row, column=c_idx).value or "")
                if any(k in h_val for k in ["불량수", "건수"]):
                    val_col = c_idx
                    break

            data_ref = Reference(ws, min_col=val_col, min_row=h_row, max_row=e_row)
            cats_ref = Reference(ws, min_col=1, min_row=h_row + 1, max_row=e_row)
            chart.add_data(data_ref, titles_from_data=True)
            chart.set_categories(cats_ref)
            chart.legend = None
            ws.add_chart(chart, "I2")


def _glance_rows(df: pd.DataFrame, threshold: float, report: str) -> list[dict]:
    """엑셀 첫 시트용 '한눈에 보기' (화면 맨 위 요약과 같은 내용)"""
    from data_agent.summary import build_glance, glance_to_lines  # 지연 import (순환 방지)

    try:
        g = build_glance(df, threshold, report or "")
    except Exception as e:
        return [{"구분": "① 분석 결과 요약", "내용": f"요약을 만들지 못했습니다 ({type(e).__name__})"}]
    rows = []
    for title, lines in glance_to_lines(g):
        for i, line in enumerate(lines):
            rows.append({"구분": title if i == 0 else "", "내용": line if title.startswith("①") else f"{i + 1}. {line}"})
    return rows


def _write_glance_sheet(writer, df: pd.DataFrame, threshold: float, report: str, sheet_name: str = "0_한눈에보기") -> None:
    pd.DataFrame(_glance_rows(df, threshold, report)).to_excel(writer, index=False, sheet_name=sheet_name)
    ws = writer.sheets[sheet_name]
    _style_worksheet(ws)
    ws.column_dimensions["A"].width = 22
    ws.column_dimensions["B"].width = 100


def export_analysis_to_excel(
        df: pd.DataFrame,
        summary_df: pd.DataFrame,
        report_text: str,
        elapsed_time: float,
        mode: str,
        aux_sheets: dict[str, pd.DataFrame] | None = None,
        threshold: float = DEFAULT_DEFECT_THRESHOLD,
        analyzed_at: str = None
) -> bytes:
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        # 피드백 반영: 첫 시트에 화면과 같은 '한눈에 보기' (요약 > 주요 문제 > 개선할 부분)
        _write_glance_sheet(writer, df, threshold, report_text)
        report_rows = [
            {"구분 항목": "분석 AI 엔진", "상세 분석 내용": mode},
            {"구분 항목": "총 소요 시간", "상세 분석 내용": f"{elapsed_time}초"},
            {"구분 항목": "핵심 데이터 건수", "상세 분석 내용": f"총 {len(df)}건"},
        ]
        report_rows.extend(parse_report_into_sections(report_text))

        pd.DataFrame(report_rows).to_excel(writer, index=False, sheet_name="1_AI분석리포트")
        _style_worksheet(writer.sheets["1_AI분석리포트"])

        _write_stat_tables_and_chart_to_sheet(writer, df, aux_sheets=aux_sheets, sheet_name="2_시트통합요약_및_핵심집계", threshold=threshold)

        df.to_excel(writer, index=False, sheet_name="3_핵심원본데이터")
        _style_worksheet(writer.sheets["3_핵심원본데이터"])

    return output.getvalue()


def export_combined_analysis_to_excel(
        df: pd.DataFrame,
        saved_results: dict,
        model_labels: dict[str, str],
        aux_sheets: dict[str, pd.DataFrame] | None = None,
        threshold: float = DEFAULT_DEFECT_THRESHOLD
) -> bytes:
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        _first_report = next(iter(saved_results.values()), {}).get("report", "") if saved_results else ""
        _write_glance_sheet(writer, df, threshold, _first_report)
        comp_rows = []
        for m_code, res in saved_results.items():
            sections = parse_report_into_sections(res.get("report", ""))
            sec_map = {s["구분 항목"]: s["상세 분석 내용"] for s in sections}

            status_val = sec_map.get("자동 기준 판정 요약", "판정 완료")
            trend_val = next((v for k, v in sec_map.items() if "1." in k or "추세" in k or "현황" in k), "")
            anom_val = next((v for k, v in sec_map.items() if "2." in k or "이상" in k or "주의" in k or "색상" in k), "")
            cause_val = next((v for k, v in sec_map.items() if "3." in k or "원인" in k or "가설" in k), "")
            action_val = next((v for k, v in sec_map.items() if "4." in k or "조치" in k), "")

            comp_rows.append({
                "AI 모델명": model_labels.get(m_code, m_code),
                "소요 시간(초)": float(res.get("elapsed_time", 0.0)),
                "자동 판정 요약": _format_section_text_for_excel(status_val),
                "1. 시트 종합 현황 및 추세": _format_section_text_for_excel(trend_val) or "개별 시트 참조",
                "2. 주요 이상·강조 항목 해석": _format_section_text_for_excel(anom_val) or "개별 시트 참조",
                "3. 데이터 근거 원인 가설": _format_section_text_for_excel(cause_val) or "개별 시트 참조",
                "4. 실무 조치 제안": _format_section_text_for_excel(action_val) or "개별 시트 참조",
            })

        comp_df = pd.DataFrame(comp_rows)
        comp_df.to_excel(writer, index=False, sheet_name="1_모델별_종합비교")
        ws_comp = writer.sheets["1_모델별_종합비교"]
        _style_worksheet(ws_comp)

        if len(comp_rows) >= 1:
            speed_chart = BarChart()
            speed_chart.type = "col"
            speed_chart.style = 11
            speed_chart.title = "AI 모델별 분석 소요 시간(초) 비교"
            speed_chart.y_axis.title = "소요 시간(초)"
            speed_chart.x_axis.title = "AI 모델"
            speed_chart.width = 15
            speed_chart.height = 9

            data_ref = Reference(ws_comp, min_col=2, min_row=1, max_row=len(comp_rows) + 1)
            cats_ref = Reference(ws_comp, min_col=1, min_row=2, max_row=len(comp_rows) + 1)
            speed_chart.add_data(data_ref, titles_from_data=True)
            speed_chart.set_categories(cats_ref)
            speed_chart.legend = None
            ws_comp.add_chart(speed_chart, "I2")

        _write_stat_tables_and_chart_to_sheet(writer, df, aux_sheets=aux_sheets, sheet_name="2_시트통합요약_및_핵심집계", threshold=threshold)

        df.to_excel(writer, index=False, sheet_name="3_핵심원본데이터")
        _style_worksheet(writer.sheets["3_핵심원본데이터"])

        for m_code, res in saved_results.items():
            safe_sheet = f"리포트_{m_code}"[:31]
            m_rows = [
                {"구분 항목": "AI 모델명", "상세 분석 내용": model_labels.get(m_code, m_code)},
                {"구분 항목": "소요 시간", "상세 분석 내용": f"{res.get('elapsed_time', 0.0)}초"},
            ]
            m_rows.extend(parse_report_into_sections(res.get("report", "")))
            pd.DataFrame(m_rows).to_excel(writer, index=False, sheet_name=safe_sheet)
            _style_worksheet(writer.sheets[safe_sheet])

    return output.getvalue()


def _set_cell_bg(cell, hex_color):
    shading = parse_xml(f'<w:shd {nsdecls("w")} w:fill="{hex_color}"/>')
    cell._tc.get_or_add_tcPr().append(shading)


def _set_cell_margins(cell, top=90, bottom=90, left=130, right=130):
    tcPr = cell._tc.get_or_add_tcPr()
    tcMar = OxmlElement('w:tcMar')
    for m, val in [('top', top), ('bottom', bottom), ('left', left), ('right', right)]:
        node = OxmlElement(f'w:{m}')
        node.set(qn('w:w'), str(val))
        node.set(qn('w:type'), 'dxa')
        tcMar.append(node)
    tcPr.append(tcMar)


def _set_table_borders(table, border_color="CBD5E1", header_color="059669"):
    tblPr = table._tbl.tblPr
    borders = parse_xml(f'''
        <w:tblBorders {nsdecls("w")}>
            <w:top w:val="single" w:sz="10" w:space="0" w:color="{header_color}"/>
            <w:bottom w:val="single" w:sz="10" w:space="0" w:color="{header_color}"/>
            <w:insideH w:val="single" w:sz="4" w:space="0" w:color="{border_color}"/>
            <w:insideV w:val="single" w:sz="4" w:space="0" w:color="E2E8F0"/>
            <w:left w:val="none"/>
            <w:right w:val="none"/>
        </w:tblBorders>
    ''')
    tblPr.append(borders)


def _add_styled_table(doc: Document, headers: list[str], rows: list[list[str]], col_widths_in: list[float]):
    tbl = doc.add_table(rows=1 + len(rows), cols=len(headers))
    tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    tbl.autofit = False
    _set_table_borders(tbl)

    hdr_row = tbl.rows[0]
    trPr = hdr_row._tr.get_or_add_trPr()
    trPr.append(parse_xml(f'<w:tblHeader {nsdecls("w")}/>'))
    trPr.append(parse_xml(f'<w:cantSplit {nsdecls("w")}/>'))

    for idx, h_text in enumerate(headers):
        cell = hdr_row.cells[idx]
        cell.width = Inches(col_widths_in[idx])
        cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
        _set_cell_bg(cell, "059669")
        _set_cell_margins(cell, top=85, bottom=85, left=100, right=100)
        p = cell.paragraphs[0]
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        r = p.add_run(h_text)
        r.font.name = '맑은 고딕'
        r._element.rPr.rFonts.set(qn('w:eastAsia'), '맑은 고딕')
        r.font.size = Pt(9.5)
        r.font.bold = True
        r.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)

    for r_idx, row_vals in enumerate(rows):
        row = tbl.rows[r_idx + 1]
        row._tr.get_or_add_trPr().append(parse_xml(f'<w:cantSplit {nsdecls("w")}/>'))
        bg_row = "FFFFFF" if r_idx % 2 == 0 else "F8FAFC"
        for c_idx, val in enumerate(row_vals):
            cell = row.cells[c_idx]
            cell.width = Inches(col_widths_in[c_idx])
            cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
            bg = "F0FDF4" if c_idx == 0 else bg_row
            _set_cell_bg(cell, bg)
            _set_cell_margins(cell, top=75, bottom=75, left=100, right=100)
            p = cell.paragraphs[0]
            p.paragraph_format.line_spacing = 1.2
            if c_idx == 0 or (c_idx == len(headers) - 1 and len(str(val)) < 15):
                p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            r = p.add_run(str(val))
            r.font.name = '맑은 고딕'
            r._element.rPr.rFonts.set(qn('w:eastAsia'), '맑은 고딕')
            r.font.size = Pt(9)
            if c_idx == 0:
                r.font.bold = True
                r.font.color.rgb = RGBColor(0x06, 0x5F, 0x46)
            else:
                r.font.color.rgb = RGBColor(0x1F, 0x29, 0x37)


def _add_glance_docx(doc: Document, df: pd.DataFrame, threshold: float, report: str) -> None:
    """워드 첫 장 '한눈에 보기' 블록 (화면 맨 위 요약과 같은 내용)"""
    from data_agent.summary import build_glance, glance_to_lines  # 지연 import (순환 방지)

    try:
        g = build_glance(df, threshold, report or "")
    except Exception as e:
        p = doc.add_paragraph()
        p.add_run(f"요약을 만들지 못했습니다 ({type(e).__name__})")
        return
    warn = g.get("status") == "warn"

    p_t = doc.add_paragraph()
    p_t.paragraph_format.space_after = Pt(6)
    r_t = p_t.add_run("한눈에 보기")
    r_t.font.bold = True
    r_t.font.size = Pt(13)
    r_t.font.color.rgb = RGBColor(0x06, 0x4E, 0x3B)

    box = doc.add_table(rows=1, cols=1)
    box.alignment = WD_TABLE_ALIGNMENT.CENTER
    c = box.cell(0, 0)
    c.width = Inches(6.77)
    _set_cell_bg(c, "FEF2F2" if warn else "ECFDF5")
    _set_cell_margins(c, top=120, bottom=120, left=180, right=180)
    r_h = c.paragraphs[0].add_run(("[기준 초과] " if warn else "[이상 없음] ") + g.get("headline", ""))
    r_h.font.bold = True
    r_h.font.size = Pt(12)
    r_h.font.color.rgb = RGBColor(0x99, 0x1B, 0x1B) if warn else RGBColor(0x06, 0x5F, 0x46)

    for title, lines in glance_to_lines(g):
        p_h = doc.add_paragraph()
        p_h.paragraph_format.space_before = Pt(10)
        p_h.paragraph_format.space_after = Pt(3)
        p_h.paragraph_format.keep_with_next = True
        r = p_h.add_run(title)
        r.font.bold = True
        r.font.size = Pt(11)
        r.font.color.rgb = RGBColor(0x04, 0x78, 0x57)
        body = lines[1:] if title.startswith("①") else lines  # ①의 첫 줄(headline)은 위 상자에 이미 있음
        for i, line in enumerate(body, 1):
            p = doc.add_paragraph()
            p.paragraph_format.left_indent = Inches(0.2)
            p.paragraph_format.space_after = Pt(2)
            lead = "• " if title.startswith("①") else f"{i}. "
            r1 = p.add_run(lead)
            r1.font.bold = True
            r1.font.color.rgb = RGBColor(0x05, 0x96, 0x69)
            r2 = p.add_run(line)
            r2.font.color.rgb = RGBColor(0x1F, 0x29, 0x37)

    p_n = doc.add_paragraph()
    p_n.paragraph_format.space_before = Pt(8)
    r_n = p_n.add_run(f"※ 기준값 {threshold}%: 문제 비율(불량률·빈칸 비율·FAIL 비율 등)이 이 값을 넘으면 기준 초과로 봅니다. 자세한 근거는 다음 내용과 엑셀 통계표를 보세요.")
    r_n.font.size = Pt(8.5)
    r_n.font.color.rgb = RGBColor(0x6B, 0x72, 0x80)


def export_analysis_to_docx(
        target_df: pd.DataFrame,
        report: str,
        elapsed: float,
        model_name: str,
        threshold: float = DEFAULT_DEFECT_THRESHOLD,
        analyzed_at: str = None
) -> bytes:
    doc = Document()
    for section in doc.sections:
        section.page_width = Inches(8.27)
        section.page_height = Inches(11.69)
        section.top_margin = Inches(0.75)
        section.bottom_margin = Inches(0.75)
        section.left_margin = Inches(0.75)
        section.right_margin = Inches(0.75)

    style_normal = doc.styles['Normal']
    style_normal.font.name = '맑은 고딕'
    style_normal.font.size = Pt(10)
    style_normal._element.rPr.rFonts.set(qn('w:eastAsia'), '맑은 고딕')

    analyzed_at_str = analyzed_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    tbl = doc.add_table(rows=1, cols=1)
    tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    cell = tbl.cell(0, 0)
    cell.width = Inches(6.77)
    _set_cell_bg(cell, "064E3B")
    _set_cell_margins(cell, top=160, bottom=160, left=200, right=200)

    p1 = cell.paragraphs[0]
    r1 = p1.add_run(f"AI 데이터 분석 리포트  |  {model_name}")
    r1.font.color.rgb = RGBColor(0xA7, 0xF3, 0xD0)
    r1.font.bold = True
    r1.font.size = Pt(9.5)

    p2 = cell.add_paragraph()
    r2 = p2.add_run("사내 데이터 심층 분석 및 실무 조치 제안서")
    r2.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
    r2.font.bold = True
    r2.font.size = Pt(16.5)

    p3 = cell.add_paragraph()
    r3 = p3.add_run(f"분석 일시: {analyzed_at_str}  |  소요 시간: {elapsed}초  |  데이터 건수: {len(target_df):,}건")
    r3.font.color.rgb = RGBColor(0xD1, 0xFA, 0xE5)
    r3.font.size = Pt(9)

    doc.add_paragraph()

    # 피드백 반영: 첫 장에 화면과 같은 '한눈에 보기', 판정은 여기서 한 번만
    _add_glance_docx(doc, target_df, threshold, report)

    parsed_sections = parse_report_into_sections(report)
    for sec in parsed_sections:
        if sec["구분 항목"] == "자동 기준 판정 요약":
            continue
        p_head = doc.add_paragraph()
        p_head.paragraph_format.space_before = Pt(16)
        p_head.paragraph_format.space_after = Pt(6)
        p_head.paragraph_format.keep_with_next = True
        pPr = p_head._p.get_or_add_pPr()
        pBdr = parse_xml(f'<w:pBdr {nsdecls("w")}><w:bottom w:val="single" w:sz="12" w:space="4" w:color="059669"/></w:pBdr>')
        pPr.append(pBdr)

        r_head = p_head.add_run(sec["구분 항목"])
        r_head.font.bold = True
        r_head.font.size = Pt(12)
        r_head.font.color.rgb = RGBColor(0x04, 0x78, 0x57)

        lines = sec["상세 분석 내용"].splitlines()
        for line in lines:
            line = line.strip()
            if not line:
                continue

            p_body = doc.add_paragraph()
            p_body.paragraph_format.space_before = Pt(2)
            p_body.paragraph_format.space_after = Pt(4)
            p_body.paragraph_format.line_spacing = 1.3

            if line.startswith("-") or line.startswith("*"):
                line = line[1:].strip()
                p_body.paragraph_format.left_indent = Inches(0.2)
                r_bul = p_body.add_run("• ")
                r_bul.font.color.rgb = RGBColor(0x05, 0x96, 0x69)
                r_bul.font.bold = True

            bold_parts = re.split(r'(\*\*.*?\*\*)', line)
            for part in bold_parts:
                if part.startswith("**") and part.endswith("**"):
                    r_text = p_body.add_run(part[2:-2])
                    r_text.font.bold = True
                    r_text.font.color.rgb = RGBColor(0x11, 0x18, 0x27)
                else:
                    r_text = p_body.add_run(part)
                    r_text.font.color.rgb = RGBColor(0x37, 0x41, 0x51)

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def export_combined_analysis_to_docx(
        target_df: pd.DataFrame,
        results_dict: dict,
        model_labels: dict,
        threshold: float = DEFAULT_DEFECT_THRESHOLD
) -> bytes:
    doc = Document()
    for section in doc.sections:
        section.page_width = Inches(8.27)
        section.page_height = Inches(11.69)
        section.top_margin = Inches(0.75)
        section.bottom_margin = Inches(0.75)
        section.left_margin = Inches(0.75)
        section.right_margin = Inches(0.75)

    style_normal = doc.styles['Normal']
    style_normal.font.name = '맑은 고딕'
    style_normal.font.size = Pt(10)
    style_normal._element.rPr.rFonts.set(qn('w:eastAsia'), '맑은 고딕')

    first_res = next(iter(results_dict.values()))
    analyzed_at_str = first_res.get("analyzed_at") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    tbl = doc.add_table(rows=1, cols=1)
    tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    cell = tbl.cell(0, 0)
    cell.width = Inches(6.77)
    _set_cell_bg(cell, "064E3B")
    _set_cell_margins(cell, top=160, bottom=160, left=200, right=200)

    p1 = cell.paragraphs[0]
    r1 = p1.add_run("전체 AI 모델 종합 비교 리포트")
    r1.font.color.rgb = RGBColor(0xA7, 0xF3, 0xD0)
    r1.font.bold = True
    r1.font.size = Pt(9.5)

    p2 = cell.add_paragraph()
    r2 = p2.add_run("사내 데이터 다중 AI 동시 분석 결과서")
    r2.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
    r2.font.bold = True
    r2.font.size = Pt(16.5)

    p3 = cell.add_paragraph()
    r3 = p3.add_run(f"분석 일시: {analyzed_at_str}  |  대상 데이터: 총 {len(target_df):,}건")
    r3.font.color.rgb = RGBColor(0xD1, 0xFA, 0xE5)
    r3.font.size = Pt(9)

    doc.add_paragraph()

    _add_glance_docx(doc, target_df, threshold, first_res.get("report", ""))

    summary_rows = []
    for m_code, r_data in results_dict.items():
        summary_rows.append([model_labels.get(m_code, m_code), f"{r_data['elapsed_time']}초"])

    doc.add_paragraph()
    _add_styled_table(
        doc,
        ["AI 모델", "분석 시간"],
        summary_rows,
        [4.0, 2.77]
    )

    p_info = doc.add_paragraph()
    p_info.paragraph_format.space_before = Pt(10)
    r_info = p_info.add_run("※ 2페이지부터 각 AI 모델별 상세 분석 리포트가 이어집니다.")
    r_info.font.color.rgb = RGBColor(0x6B, 0x72, 0x80)
    r_info.font.size = Pt(9)

    for idx, (m_code, r_data) in enumerate(results_dict.items()):
        p_break = doc.add_paragraph()
        p_break.add_run().add_break()
        p_break.paragraph_format.page_break_before = True

        m_label = model_labels.get(m_code, m_code)

        p_mhead = doc.add_paragraph()
        p_mhead.paragraph_format.space_before = Pt(0)
        p_mhead.paragraph_format.space_after = Pt(10)
        pPr = p_mhead._p.get_or_add_pPr()
        pBdr = parse_xml(f'<w:pBdr {nsdecls("w")}><w:bottom w:val="single" w:sz="18" w:space="6" w:color="059669"/></w:pBdr>')
        pPr.append(pBdr)

        r_mhead = p_mhead.add_run(f"■ {idx + 1}. {m_label} 상세 리포트")
        r_mhead.font.bold = True
        r_mhead.font.size = Pt(14)
        r_mhead.font.color.rgb = RGBColor(0x06, 0x4E, 0x3B)

        parsed_sections = parse_report_into_sections(r_data["report"])
        for sec in parsed_sections:
            if sec["구분 항목"] == "자동 기준 판정 요약":
                continue
            p_head = doc.add_paragraph()
            p_head.paragraph_format.space_before = Pt(12)
            p_head.paragraph_format.space_after = Pt(4)
            p_head.paragraph_format.keep_with_next = True

            r_head = p_head.add_run(sec["구분 항목"])
            r_head.font.bold = True
            r_head.font.size = Pt(11)
            r_head.font.color.rgb = RGBColor(0x04, 0x78, 0x57)

            lines = sec["상세 분석 내용"].splitlines()
            for line in lines:
                line = line.strip()
                if not line:
                    continue

                p_body = doc.add_paragraph()
                p_body.paragraph_format.space_before = Pt(1)
                p_body.paragraph_format.space_after = Pt(3)
                p_body.paragraph_format.line_spacing = 1.2

                if line.startswith("-") or line.startswith("*"):
                    line = line[1:].strip()
                    p_body.paragraph_format.left_indent = Inches(0.2)
                    r_bul = p_body.add_run("• ")
                    r_bul.font.color.rgb = RGBColor(0x05, 0x96, 0x69)
                    r_bul.font.bold = True

                bold_parts = re.split(r'(\*\*.*?\*\*)', line)
                for part in bold_parts:
                    if part.startswith("**") and part.endswith("**"):
                        r_text = p_body.add_run(part[2:-2])
                        r_text.font.bold = True
                        r_text.font.color.rgb = RGBColor(0x11, 0x18, 0x27)
                    else:
                        r_text = p_body.add_run(part)
                        r_text.font.color.rgb = RGBColor(0x37, 0x41, 0x51)

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()
