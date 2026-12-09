"""
TC 내용 품질 점검 (2026-12-09)

사용자 기준
- 짧은 문장, '확인한다'·'정상 동작' 같은 표현은 작성 의도일 수 있으므로 문제로 보지 않음.
- 절차(Procedure/Step)가 있는데 기대결과(Expected Result / Pass/Fail Criteria) 칸이 비어 있거나 오기('-', 한 글자)면 알림.
  단, 기대결과가 '별도 컬럼'으로 있을 때만 (절차+결과를 한 칸에 합친 양식은 건너뜀).
- 중복 TC: 완전 동일 / 절차·기대결과만 동일 / (bge-m3가 있으면) 표현만 바꾼 중복.
- LLM 판단: 기대결과가 절차와 맞지 않는 TC만 지적 (버튼으로 실행, 건수 제한).

숫자·후보 선정은 모두 코드 규칙으로 하고(같은 파일이면 항상 같은 결과), LLM은 3단계 판단에만 사용.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import urllib.request

import numpy as np
import pandas as pd

from data_agent.excel_exporter import _blank_mask, _detect_id_col, suspect_value_mask, text_series

_STEP_KEYS = ("procedure", "test step", "steps", "step", "절차", "수행 방법", "테스트 방법", "action")
_EXPECTED_KEYS = ("expected", "기대", "pass/fail criteria", "pass fail criteria", "criteria", "판정 기준", "판정기준", "합격 기준")
_STEP_EXCLUDE = ("expected", "기대", "criteria", "result", "결과")
_CONTENT_KEYS = ("title", "제목", "description", "설명", "purpose", "목적", "precondition", "pre-condition", "사전",
                 "inputdata", "input data", "입력") + _STEP_KEYS + _EXPECTED_KEYS

DUP_EMBED_THRESHOLD = 0.97   # bge-m3 코사인 유사도 (문구만 다르고 내용이 같은 수준)
DUP_MAX_ROWS = 3000
DUP_MAX_PAIRS = 100
EMBED_MODEL = os.getenv("EMBED_MODEL_NAME", "bge-m3")


def _col_has(col, keys) -> bool:
    n = str(col).lower()
    return any(k in n for k in keys)


def find_step_columns(df: pd.DataFrame) -> list:
    return [c for c in df.columns if _col_has(c, _STEP_KEYS) and not _col_has(c, _STEP_EXCLUDE)]


def find_expected_columns(df: pd.DataFrame) -> list:
    return [c for c in df.columns if _col_has(c, _EXPECTED_KEYS) and not _col_has(c, ("actual", "실제"))]


def find_content_columns(df: pd.DataFrame) -> list:
    return [c for c in df.columns if _col_has(c, _CONTENT_KEYS) and not _col_has(c, ("actual", "실제", "id"))]


def _num_suffix(col) -> str:
    m = re.search(r"(\d+)\s*$", str(col))
    return m.group(1) if m else ""


def _pair_step_expected(df: pd.DataFrame) -> list[tuple]:
    """(절차 컬럼, 기대결과 컬럼) 짝. Step 1/Expected 1처럼 번호가 있으면 번호끼리, 아니면 첫 컬럼끼리."""
    steps, exps = find_step_columns(df), find_expected_columns(df)
    if not steps or not exps:
        return []
    exp_by_num = {_num_suffix(c): c for c in exps if _num_suffix(c)}
    pairs = [(s, exp_by_num[_num_suffix(s)]) for s in steps if _num_suffix(s) and _num_suffix(s) in exp_by_num]
    return pairs or [(steps[0], exps[0])]


def _ids(df: pd.DataFrame) -> pd.Series:
    id_col = _detect_id_col(df)
    if id_col is not None:
        return text_series(df[id_col]).str.strip()
    return pd.Series([f"{i + 2}행" for i in range(len(df))], index=df.index)  # 엑셀 행 번호(헤더 1행)


def _short(s: str, n: int = 60) -> str:
    s = re.sub(r"\s+", " ", str(s).replace("_x000D_", " ")).strip()
    return s if len(s) <= n else s[:n] + "…"


# ---------------- 1) 절차 있음 + 기대결과 빈칸/오기 ----------------
def find_steps_without_expected(df: pd.DataFrame) -> pd.DataFrame:
    rows = []
    ids = _ids(df)
    for s_col, e_col in _pair_step_expected(df):
        step_filled = ~_blank_mask(df[s_col]) & ~suspect_value_mask(df[s_col])
        e_blank = _blank_mask(df[e_col])
        e_susp = suspect_value_mask(df[e_col])
        hit = step_filled & (e_blank | e_susp)
        for idx in df.index[hit]:
            rows.append({
                "TC ID": ids[idx],
                "문제": "기대결과 미기입" if e_blank[idx] else "기대결과 오기 의심",
                "절차 컬럼": s_col,
                "기대결과 컬럼": e_col,
                "기대결과 값": "" if e_blank[idx] else str(df.at[idx, e_col]).strip(),
                "절차 내용(요약)": _short(df.at[idx, s_col]),
            })
    return pd.DataFrame(rows)


# ---------------- 2) 중복 TC ----------------
_EMBED_CACHE: dict[str, np.ndarray] = {}
_CACHE_LOCK = threading.Lock()
_EMBED_FAIL_UNTIL = 0.0  # 임베딩 실패 후 60초간 재시도 안 함 (화면 조작마다 대기하지 않도록)


def _row_texts(df: pd.DataFrame, cols: list) -> pd.Series:
    parts = [text_series(df[c]).str.strip() for c in cols]
    joined = parts[0]
    for p in parts[1:]:
        joined = joined + " | " + p
    return joined.str.replace("_x000D_", " ", regex=False).str.replace(r"\s+", " ", regex=True).str.strip(" |")


def _norm(t: str) -> str:
    return re.sub(r"[\s\W_]+", "", str(t).lower())


def _numbers(t: str) -> tuple:
    return tuple(re.findall(r"\d+(?:\.\d+)?", str(t)))


def _ollama_embed(texts: list[str]) -> np.ndarray | None:
    """Ollama bge-m3 임베딩. 실패하면 None (글자 유사도로 대체)."""
    key = hashlib.sha1(("\x1f".join(texts) + EMBED_MODEL).encode("utf-8")).hexdigest()
    global _EMBED_FAIL_UNTIL
    with _CACHE_LOCK:
        if key in _EMBED_CACHE:
            return _EMBED_CACHE[key]
        if time.time() < _EMBED_FAIL_UNTIL:
            return None
    base = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/")
    vecs = []
    try:
        for i in range(0, len(texts), 64):
            body = json.dumps({"model": EMBED_MODEL, "input": [t[:2000] for t in texts[i:i + 64]]}).encode("utf-8")
            req = urllib.request.Request(f"{base}/api/embed", data=body, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            vecs.extend(data.get("embeddings") or [])
        if len(vecs) != len(texts):
            raise ValueError("임베딩 개수 불일치")
        m = np.asarray(vecs, dtype=np.float32)
        m /= np.linalg.norm(m, axis=1, keepdims=True) + 1e-9
    except Exception:
        with _CACHE_LOCK:
            _EMBED_FAIL_UNTIL = time.time() + 60
        return None
    with _CACHE_LOCK:
        if len(_EMBED_CACHE) > 20:
            _EMBED_CACHE.clear()
        _EMBED_CACHE[key] = m
    return m


def _words(t: str) -> set:
    return set(re.findall(r"[0-9A-Za-z가-힣_]+", str(t).lower()))


def _group_exact(keys: list[str], idx: list, ids: pd.Series, texts: list[str], kind: str, skip: set) -> list[dict]:
    groups: dict[str, list[int]] = {}
    for k, key in enumerate(keys):
        if key and k not in skip:
            groups.setdefault(key, []).append(k)
    rows = []
    for members in groups.values():
        if len(members) < 2:
            continue
        skip.update(members)
        rows.append({
            "유형": kind,
            "TC ID 묶음": ", ".join(ids[idx[k]] for k in members),
            "건수": len(members),
            "유사도": "100%",
            "내용 (요약)": _short(texts[members[0]], 80),
        })
    return rows


def find_duplicate_tcs(df: pd.DataFrame, use_embedding: bool = True) -> tuple[pd.DataFrame, str]:
    """
    반환: (중복 의심 표, 사용한 방식 설명)
    1) 내용 완전 동일: 제목·설명·절차·기대결과를 공백/기호 무시하고 비교해 같음
    2) 사전조건·입력데이터·절차·기대결과가 모두 같고 제목/설명만 다름: 복사 후 절차·입력을 안 고친 경우가 많음
    3) 표현만 다른 중복 의심: bge-m3 의미 유사도 0.97 이상 + 숫자 동일 + 단어가 3개 이상 다름(=문장을 바꿔 쓴 것)
       init/deinit, RC/EP처럼 단어 1~2개만 다른 TC는 의도된 변형 TC이므로 중복으로 보지 않음
       (글자 유사도만으로는 이 구분이 안 돼 오탐이 많아서, 임베딩을 못 쓰면 1·2번만 점검)
    """
    cols = find_content_columns(df)
    if not cols or len(df) < 2:
        return pd.DataFrame(), "내용 컬럼 없음"
    if len(df) > DUP_MAX_ROWS:
        return pd.DataFrame(), f"행이 {DUP_MAX_ROWS}건을 넘어 중복 점검 생략"

    texts_s = _row_texts(df, cols)
    valid = texts_s.str.len() >= 10
    idx = list(df.index[valid])
    if len(idx) < 2:
        return pd.DataFrame(), "비교할 내용 없음"
    texts = [texts_s[i] for i in idx]
    ids = _ids(df)
    skip: set = set()

    rows = _group_exact([_norm(t) for t in texts], idx, ids, texts, "내용 완전 동일", skip)

    pairs = _pair_step_expected(df)
    if pairs:
        s_col, e_col = pairs[0]
        # 입력 데이터·사전조건이 다르면 파라미터만 바꾼 정상 TC (예: 같은 절차에 16bit/24bit/32bit 음원)
        extra = [c for c in df.columns if _col_has(c, ("inputdata", "input data", "입력", "precondition", "pre-condition", "사전"))]
        se = _row_texts(df.loc[idx], extra + [s_col, e_col])
        se_keys = [_norm(se[i]) if len(_norm(se[i])) >= 10 else "" for i in idx]
        rows += _group_exact(se_keys, idx, ids, texts, "절차·입력·기대결과 동일 (제목/설명만 다름)", skip)

    method = "완전 일치 비교"
    if use_embedding:
        m = _ollama_embed(texts)
        if m is None:
            method = f"완전 일치 비교 (의미 유사도 모델 {EMBED_MODEL} 연결 안 됨)"
        else:
            method = f"완전 일치 + 의미 유사도({EMBED_MODEL})"
            sim = m @ m.T
            np.fill_diagonal(sim, -1.0)
            nums = [_numbers(t) for t in texts]
            words = [_words(t) for t in texts]
            ii, jj = np.where(np.triu(sim >= DUP_EMBED_THRESHOLD, k=1))
            near = []
            for a, b in zip(ii.tolist(), jj.tolist()):
                if a in skip or b in skip or nums[a] != nums[b]:
                    continue
                if len(words[a] ^ words[b]) < 3:
                    continue
                near.append((float(sim[a, b]), a, b))
            for score, a, b in sorted(near, reverse=True)[:DUP_MAX_PAIRS]:
                rows.append({
                    "유형": "표현만 다른 중복 의심",
                    "TC ID 묶음": f"{ids[idx[a]]}, {ids[idx[b]]}",
                    "건수": 2,
                    "유사도": f"{score * 100:.1f}%",
                    "내용 (요약)": _short(texts[a], 80),
                })
    if not rows:
        return pd.DataFrame(), method
    return pd.DataFrame(rows).head(DUP_MAX_PAIRS).reset_index(drop=True), method


def is_tc_like(df: pd.DataFrame) -> bool:
    return bool(find_step_columns(df) or find_expected_columns(df))


# ---------------- 3) LLM: 기대결과가 절차와 맞지 않는 TC ----------------
LLM_BATCH_SIZE = 12


_RULE_ECHO_PATTERNS = ("관련이 없는 기능·화면·값을 말하는 경우", "모순되는 경우만 해당", "불일치일 때만", "이유 한 문장")


def build_llm_check_prompt(batch: list[dict]) -> str:
    lines = "\n".join(
        f"{r['id']} || 제목: {_short(r.get('title', ''), 80)} || 절차: {_short(r['step'], 400)} || 기대결과: {_short(r['expected'], 300)}"
        for r in batch
    )
    return (
        "당신은 소프트웨어 테스트 케이스(TC) 검토자입니다. 아래 각 TC의 '절차'와 '기대결과'가 서로 맞는지만 판단하십시오.\n"
        "[판단 기준]\n"
        "- 불일치: 기대결과가 절차에서 하지 않은 다른 기능·화면을 말하거나, 절차의 동작과 정면으로 모순될 때만 해당합니다.\n"
        "- 적합: 문장이 짧거나 '확인한다'·'정상 동작한다'처럼 간단히 쓴 경우, "
        "그리고 오류·실패·미적용·삭제처럼 예외 상황을 검증하는 TC(예: 잘못된 값 입력 → 오류 메시지 표시)는 절차와 이어지면 적합입니다.\n"
        "- 확신이 없으면 반드시 '적합'으로 판단하십시오.\n"
        "[출력 형식] TC마다 한 줄, 다른 말은 쓰지 마십시오.\n"
        "TC ID | 적합 또는 불일치 | (불일치일 때만) 절차의 어떤 동작과 기대결과의 어떤 문구가 왜 안 맞는지 실제 문구를 인용한 한 문장\n\n"
        f"[TC 목록]\n{lines}\n"
    )


def parse_llm_check_output(text: str, valid_ids: list[str]) -> list[dict]:
    out = []
    id_set = set(valid_ids)
    for line in str(text).splitlines():
        parts = [p.strip(" *`-") for p in line.split("|")]
        if len(parts) < 2:
            continue
        tid = parts[0].strip()
        if tid not in id_set:
            continue
        verdict = parts[1].replace(" ", "")
        reason = parts[2].strip() if len(parts) > 2 else ""
        if "불일치" not in verdict:
            continue
        # 판단 기준 문장을 그대로 베낀 '이유'는 근거 없는 판정(소형 모델의 흔한 오답) -> 제외
        if len(reason) < 8 or any(k in reason for k in _RULE_ECHO_PATTERNS):
            continue
        out.append({"TC ID": tid, "판정": "절차-기대결과 불일치", "AI 판단 이유": reason})
    return out


def build_llm_verify_prompt(row: dict, first_reason: str) -> str:
    """1차에서 불일치로 잡힌 TC를 한 건씩 다시 확인 (오탐 줄이기)"""
    return (
        "다음 소프트웨어 테스트 케이스(TC) 한 건을 검토하십시오.\n"
        f"- 제목: {_short(row.get('title', ''), 120)}\n"
        f"- 절차: {_short(row['step'], 800)}\n"
        f"- 기대결과: {_short(row['expected'], 600)}\n"
        f"- 1차 검토 의견: {first_reason}\n\n"
        "질문: 기대결과가 절차와 명확히 맞지 않습니까? 예외·오류 상황을 검증하는 TC이거나, 간단히 쓴 것뿐이라면 '적합'입니다. "
        "1차 의견이 틀렸을 수 있으니 절차와 기대결과 원문만 보고 판단하십시오.\n"
        "[출력 형식] 첫 줄에 '불일치' 또는 '적합' 한 단어만, 둘째 줄에 근거 한 문장(한국어)."
    )


def parse_llm_verify_output(text: str) -> tuple[bool, str]:
    lines = [l.strip(" *`>#-") for l in str(text).splitlines() if l.strip() and not l.strip().startswith(("*(", ">"))]
    if not lines:
        return False, ""
    head = lines[0].replace(" ", "")
    is_mismatch = head.startswith("불일치")
    return is_mismatch, (lines[1] if len(lines) > 1 else "")


def llm_check_candidates(df: pd.DataFrame, max_rows: int = 50) -> list[dict]:
    """절차·기대결과가 모두 채워진 행 (앞에서부터 max_rows건)"""
    pairs = _pair_step_expected(df)
    if not pairs:
        return []
    s_col, e_col = pairs[0]
    ids = _ids(df)
    ok = (~_blank_mask(df[s_col]) & ~suspect_value_mask(df[s_col]) &
          ~_blank_mask(df[e_col]) & ~suspect_value_mask(df[e_col]))
    title_col = next((c for c in df.columns if _col_has(c, ("title", "제목"))), None)
    rows = [{
        "id": ids[i], "step": str(df.at[i, s_col]), "expected": str(df.at[i, e_col]),
        "title": str(df.at[i, title_col]) if title_col is not None else "",
    } for i in df.index[ok]]
    return rows[:max_rows]
