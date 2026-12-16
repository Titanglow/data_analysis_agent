# data_agent/nodes/verifier_node.py
"""
AI 리포트의 숫자를 코드로 한 번 더 대조하는 검증 노드 (reporter 다음 단계).

왜 필요한가:
- 프롬프트로 '숫자는 [확정 사실]에 있는 것만 쓰라'고 해도, 작은 로컬 모델(llama3.1·qwen 7B급)은
  '37건'을 '27건'으로 쓰거나, 미기입이 있는데 '미기입 0건'이라고 쓰는 일이 생김.
- 3회 반복 비교는 '실행마다 답이 같은가(일관성)'를 사람이 보는 기능이고,
  이 노드는 '답의 숫자가 원본 집계와 맞는가(정확성)'를 코드가 자동으로 채점함.

동작:
1. AI가 쓴 부분(코드가 쓴 1·2번 제외)에서 숫자 문장을 찾아 정답표와 대조
   - 컬럼명 + N건 / N%      : 그 컬럼의 미기입·오기 의심·대상 행·N/A 값 중 하나여야 함
   - '미기입 0건/없음'      : 실제 미기입이 1건 이상이면 오류 (오기 의심도 같음)
   - 전체 N건, 기대결과 누락 N건, 중복 의심 N묶음 : 정답과 같아야 함
   - 그 밖의 N건·N%         : 집계 자료(data_summary·확정 사실) 어딘가에 있는 숫자여야 함
2. 정답과 다른 숫자가 있으면 첫 번째에 한해 '어디가 왜 틀렸는지'를 담아 reporter에 1회 재작성 요청
   (자료에서 못 찾은 숫자만 있을 때는 서버 시간을 아끼려고 재작성 없이 경고만)
3. 재작성 후에도 남은 오류는 알 수 있는 것만 코드가 정답으로 고치고, 나머지는 리포트 끝에 경고로 남김
   (경고 문구는 리포트 본문에 들어가므로 화면·엑셀·워드에 그대로 따라감)
"""
from __future__ import annotations

import re
import time
from typing import Any

MAX_RETRY = 1

# 숫자 뒤 단위: 건 / % / 묶음 (시간·개월·회차 같은 숫자는 대조하지 않음)
_NUM_UNIT = re.compile(r"(?<![\w.])(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*(건|%|묶음)")
_ZERO_WORDS = r"(?:0건|없음|없습니다|없으며|없고|없는)"
_KIND_WORDS = {
    "blank": ("미기입", "빈칸", "공란", "미기재", "비어", "빈 "),
    "suspect": ("오기",),
    "na": ("N/A", "n/a"),
}
_KIND_LABEL = {"blank": "미기입", "suspect": "오기 의심", "base": "대상 행", "na": "N/A"}


def _to_num(s: str) -> float:
    return float(s.replace(",", ""))


def _fmt(n: float) -> str:
    return str(int(n)) if float(n).is_integer() else f"{n:.1f}"


def ai_part(report: str, facts: dict) -> tuple[str, str]:
    """(코드가 쓴 앞부분, AI가 쓴 부분). 코드가 쓴 1·2번과 판정 배너는 검증 대상에서 뺌."""
    text = str(report or "")
    if (facts or {}).get("fixed_sections"):
        m3 = re.search(r"^#*\s*3\.", text, flags=re.MULTILINE)
        if m3:
            return text[: m3.start()], text[m3.start():]
    m = re.match(r"\s*>\s*\*\*.*?\*\*\s*\n", text)  # 맨 위 판정 배너(> **…**)
    if m:
        return text[: m.end()], text[m.end():]
    return "", text


def _allowed_numbers(*sources: str) -> set[float]:
    nums: set[float] = set()
    for src in sources:
        for tok in re.findall(r"\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?", str(src or "")):
            nums.add(round(_to_num(tok), 1))
    return nums


def _in_allowed(n: float, unit: str, allowed: set[float]) -> bool:
    if round(n, 1) in allowed:
        return True
    if unit == "%":  # 반올림 차이(58.7 vs 58.73) 허용
        return any(abs(n - a) <= 0.15 for a in allowed)
    return False


def _kind_of(window: str) -> str | None:
    for kind, words in _KIND_WORDS.items():
        if any(w in window for w in words):
            return kind
    return None


def check_report(report: str, facts: dict, data_summary: str, threshold: float) -> dict:
    """리포트를 채점해 {checked, errors:[…]}를 돌려줌. errors 항목은 고칠 수 있으면 fix를 가짐."""
    facts = facts or {}
    ver = facts.get("verify") or {}
    cols: dict = ver.get("columns") or {}
    head, body = ai_part(report, facts)
    allowed = _allowed_numbers(data_summary, facts.get("issue_brief", ""), facts.get("fixed_sections", ""), head)
    allowed.add(round(float(threshold or 0), 1))

    errors: list[dict] = []
    checked = 0
    claimed: set[tuple[int, int]] = set()  # 컬럼·고정 항목 검사에서 이미 본 숫자 위치

    def _add(span, msg, fix=None, hard=True):
        # hard: 정답과 다른 숫자(재작성 대상) / soft: 집계 자료에서 못 찾은 숫자(재작성 없이 경고만)
        errors.append({"span": span, "msg": msg, "fix": fix, "hard": hard})

    # 1) 컬럼명 + 숫자 (긴 이름부터 찾아 'Expected Result'가 'Result'로 잘못 잡히지 않게)
    col_names = sorted(cols, key=len, reverse=True)
    taken: list[tuple[int, int]] = []
    for col in col_names:
        if len(col) < 2:
            continue
        for m in re.finditer(r"(?<![\w])" + re.escape(col) + r"(?![\w])", body):
            if any(a <= m.start() < b for a, b in taken):
                continue
            taken.append((m.start(), m.end()))
            rest = body[m.end(): m.end() + 40]
            # 다음 컬럼명·문장 구분 전까지의 첫 'N건'만 그 컬럼의 숫자로 봄
            stop = re.search(r"[,;\n/]|\.\s|다\.|" + "|".join(re.escape(c) for c in col_names if c != col), rest)
            seg = rest[: stop.start()] if stop else rest
            nm = re.search(r"(\d+)\s*건", seg)
            if not nm:
                continue
            c = cols[col]
            n = int(nm.group(1))
            span = (m.end() + nm.start(1), m.end() + nm.end(1))
            claimed.add(span)
            checked += 1
            window = seg[: nm.start()]
            kind = _kind_of(window)
            ok_vals = {c[k] for k in ("blank", "suspect", "base", "na")}
            if kind:
                ok = n == c[kind]
                want = c[kind]
            else:
                ok = n in ok_vals
                nonzero = [k for k in ("blank", "suspect") if c[k] > 0]
                want = c[nonzero[0]] if len(nonzero) == 1 else None
            if not ok:
                label = _KIND_LABEL.get(kind or "", "")
                truth = ", ".join(f"{_KIND_LABEL[k]} {c[k]}건" for k in ("blank", "suspect") if c[k]) or "미기입·오기 의심 0건"
                _add(span, f"{col} {label + ' ' if label else ''}{n}건 → 실제는 {truth}", fix=str(want) if want is not None else None)
                continue
            # 바로 뒤 (xx.x%) 비중도 같이 확인
            pm = re.match(r"\s*\(\s*(\d+(?:\.\d+)?)\s*%", seg[nm.end():])
            if pm and c["base"]:
                p = float(pm.group(1))
                cand = [c[k] / c["base"] * 100 for k in ("blank", "suspect", "na")]
                p_span = (m.end() + nm.end() + pm.start(1), m.end() + nm.end() + pm.end(1))
                claimed.add(p_span)
                checked += 1
                if not any(abs(p - x) <= 0.15 for x in cand):
                    right = n / c["base"] * 100
                    _add(p_span, f"{col} {n}건의 비중 {_fmt(p)}% → 실제는 {right:.1f}%", fix=f"{right:.1f}")

    # 2) 고정 항목: 전체 N건, 기대결과 누락 N건, 중복 의심 N묶음
    fixed_checks = [
        (r"전체\s*(?:조회\s*)?(?:건수\s*)?[:은는이]?\s*(\d+)\s*건", ver.get("total"), "전체", "건"),
        (r"기대\s*결과\s*(?:가\s*)?(?:누락|빈)[^\n\d]{0,12}?(\d+)\s*건", ver.get("miss_n"), "기대결과 누락", "건"),
        (r"중복\s*의심[^\n\d]{0,12}?(\d+)\s*묶음", ver.get("dup_n"), "중복 의심", "묶음"),
    ]
    for pat, truth, label, unit in fixed_checks:
        if truth is None:
            continue
        for m in re.finditer(pat, body):
            span = m.span(1)
            if span in claimed:
                continue
            claimed.add(span)
            checked += 1
            if int(m.group(1)) != int(truth):
                _add(span, f"{label} {m.group(1)}{unit} → 실제는 {truth}{unit}", fix=str(truth))

    # 3) '미기입 0건/없음'처럼 0으로 단정한 문장 (컬럼명이 바로 앞에 있으면 1)에서 이미 확인)
    zero_rules = [("미기입", ver.get("blank_total")), ("오기 의심", ver.get("suspect_total"))]
    for word, total_n in zero_rules:
        if not total_n:
            continue
        pat = re.escape(word) + r"(?:\s*[·및와과]\s*(?:미기입|오기 의심))?\s*(?:은|는|이|가|도)?\s*" + _ZERO_WORDS
        for m in re.finditer(pat, body):
            before = body[max(0, m.start() - 25): m.start()]
            if any(c in before for c in col_names):
                continue
            checked += 1
            _add(None, f"'{m.group(0).strip()}'라고 썼지만 실제 {word}은(는) {total_n}건")

    # 4) 나머지 N건·N%: 집계 자료 어딘가에 있는 숫자인지
    for m in _NUM_UNIT.finditer(body):
        if m.span(1) in claimed:
            continue
        n = _to_num(m.group(1))
        unit = m.group(2)
        if unit == "%" and n in (0.0, 100.0):
            continue  # '100% 작성', '0%로 낮추기' 같은 목표·일반 표현은 대조하지 않음
        if re.search(r"목표|이내로|이하로|이상으로", body[m.end(): m.end() + 8]):
            continue  # '5건 이하로 줄이기' 같은 목표치
        checked += 1
        if not _in_allowed(n, unit, allowed):
            _add(m.span(1), f"'{m.group(0)}'는 집계 자료에서 찾을 수 없는 숫자", hard=False)
    return {"checked": checked, "errors": errors, "head_len": len(head)}


def _apply_fixes(report: str, result: dict) -> tuple[str, list[str], list[str]]:
    """고칠 수 있는 오류는 정답으로 바꾸고, 나머지는 경고 목록으로 돌려줌."""
    off = result.get("head_len", 0)
    fixes = sorted((e for e in result["errors"] if e.get("fix") and e.get("span")), key=lambda e: -e["span"][0])
    text = report
    corrected = []
    for e in fixes:
        a, b = e["span"][0] + off, e["span"][1] + off
        corrected.append(e["msg"])
        text = text[:a] + e["fix"] + text[b:]
    remaining = [e["msg"] for e in result["errors"] if not (e.get("fix") and e.get("span"))]
    return text, list(reversed(corrected)), remaining


def feedback_text(errors: list[dict]) -> str:
    lines = [f"- {e['msg']}" for e in errors[:8]]
    more = f"\n- 외 {len(errors) - 8}건" if len(errors) > 8 else ""
    return "\n".join(lines) + more


def verifier_node(state: dict[str, Any]) -> dict[str, Any]:
    """검증 + 실행 흐름도용 기록(run_trace)"""
    t0 = time.perf_counter()
    out = _verify(state)
    v = out.get("verification") or {}
    out["run_trace"] = list(state.get("run_trace") or []) + [{
        "node": "verifier", "sec": round(time.perf_counter() - t0, 3), "status": v.get("status"),
        "checked": v.get("checked", 0), "errors": len(v.get("errors") or []), "corrected": len(v.get("corrected") or []),
    }]
    return out


def _verify(state: dict[str, Any]) -> dict[str, Any]:
    report = str(state.get("report", "") or "")
    retry = int(state.get("verify_retry", 0) or 0)
    if state.get("llm_error") or not report.strip():
        return {"verification": {"status": "skipped", "checked": 0, "errors": [], "corrected": [], "retried": retry > 0},
                "verify_feedback": ""}

    facts = state.get("report_facts") or {}
    threshold = float(state.get("defect_threshold", 1.5) or 1.5)
    result = check_report(report, facts, state.get("data_summary", ""), threshold)
    errors = result["errors"]

    if not errors:
        status = "retry_pass" if retry else "pass"
        return {"verification": {"status": status, "checked": result["checked"], "errors": [], "corrected": [],
                                 "retried": retry > 0},
                "verify_feedback": ""}

    # 정답과 다른 숫자가 처음 나오면: 무엇이 틀렸는지 알려 주고 1회 재작성
    # (테스트 모드는 답이 고정이라 생략, 자료에서 못 찾은 숫자만 있으면 시간 아끼려고 경고만)
    hard = [e for e in errors if e.get("hard")]
    if hard and retry < MAX_RETRY and state.get("mode") != "mock" and not state.get("verify_retry_failed"):
        return {"verify_feedback": feedback_text(errors), "verify_retry": retry + 1,
                "verification": {"status": "retrying", "checked": result["checked"],
                                 "errors": [e["msg"] for e in errors], "corrected": [], "retried": False}}

    # 재작성 후에도 남은 오류: 고칠 수 있는 건 고치고, 나머지는 리포트 끝에 경고로 남김
    fixed_report, corrected, remaining = _apply_fixes(report, result)
    notes = []
    if corrected:
        notes.append("> 🔧 **숫자 검증**: AI가 잘못 쓴 숫자 " + f"{len(corrected)}개를 집계 값으로 고쳤습니다 — "
                     + "; ".join(corrected[:5]) + (" 외" if len(corrected) > 5 else ""))
    if remaining:
        notes.append("> ⚠️ **숫자 검증**: 집계와 맞지 않는 내용 " + f"{len(remaining)}개 — "
                     + "; ".join(remaining[:5]) + (" 외" if len(remaining) > 5 else "") + " (원본 집계표와 대조 바람)")
    fixed_report = fixed_report.rstrip() + "\n\n" + "\n>\n".join(notes)
    status = "warn" if remaining else "corrected"
    return {
        "report": fixed_report,
        "verify_feedback": "",
        "verification": {"status": status, "checked": result["checked"], "errors": remaining,
                         "corrected": corrected, "retried": retry > 0},
    }


def route_after_verify(state: dict[str, Any]) -> str:
    """검증 후 갈 곳: 재작성 요청이 있으면 reporter, 아니면 종료"""
    return "reporter" if state.get("verify_feedback") else "end"


_BADGE = {
    "pass": "✅ 숫자 검증 통과",
    "retry_pass": "🔁 1회 재작성 후 숫자 검증 통과",
    "corrected": "🔧 숫자 일부 자동 보정",
    "warn": "⚠️ 숫자 불일치 있음",
}


def verification_badge(v: dict | None) -> str:
    """화면 표시용 한 줄 (검증 결과가 없던 예전 기록은 빈 문자열)"""
    if not v or v.get("status") not in _BADGE:
        return ""
    s = v["status"]
    txt = _BADGE[s] + f" ({v.get('checked', 0)}개 대조"
    if s == "corrected":
        txt += f", {len(v.get('corrected') or [])}개 보정"
    elif s == "warn":
        txt += f", {len(v.get('errors') or [])}개 불일치"
    return txt + ")"


def verification_short(v: dict | None) -> str:
    """표 칸용 짧은 문구"""
    if not v or v.get("status") not in _BADGE:
        return "-"
    s = v["status"]
    return {"pass": "✅ 통과", "retry_pass": "🔁 재작성 후 통과",
            "corrected": f"🔧 {len(v.get('corrected') or [])}개 보정",
            "warn": f"⚠️ {len(v.get('errors') or [])}개 불일치"}[s]
