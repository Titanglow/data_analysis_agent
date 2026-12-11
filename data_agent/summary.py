# data_agent/summary.py
"""
분석 결과 '한눈에 보기' (요약 > 주요 문제 > 개선할 부분) 를 만드는 모듈. (2026-12-11 피드백 반영)

피드백: 정보·전문 용어가 많고 같은 내용이 여러 곳에 반복돼 무엇이 중요한지 바로 알기 어렵다.
-> 화면 맨 위와 엑셀·워드 첫 장에 같은 3칸 요약을 두고, 세부 통계·리포트 원문은 접어서 보여 준다.

숫자·문제 목록은 모두 코드로 계산하고(같은 파일이면 항상 같은 결과),
'개선할 부분'만 AI 리포트 4번(조치 제안)의 즉시 조치 항목에서 가져온다. AI 결과가 없으면 코드 규칙으로 만든다.
"""
from __future__ import annotations

import re

import pandas as pd

_SKIP_COLS = {"파일명", "시트명"}


def _plain(text: str, max_len: int = 140) -> str:
    """마크다운 굵게·기호를 걷어내고 한 줄로 정리"""
    s = re.sub(r"\*\*|__|`", "", str(text))
    s = re.sub(r"^\s*[-*•▶]+\s*", "", s).strip()
    s = re.sub(r"\s+", " ", s)
    return s[: max_len - 1] + "…" if len(s) > max_len else s


def extract_actions(report: str, n: int = 3) -> list[str]:
    """AI 리포트 4번(조치 제안)에서 '즉시 조치' 항목을 우선으로 최대 n개 뽑는다."""
    if not report or "LLM 호출 실패" in report:
        return []
    lines = str(report).splitlines()
    start = next((i for i, l in enumerate(lines) if re.match(r"^\s*#{1,6}\s*4\.", l)), None)
    if start is None:
        return []
    sec = []
    for l in lines[start + 1:]:
        if re.match(r"^\s*#{1,6}\s*\d+\.", l):
            break
        if l.strip():
            sec.append(l)

    bullets = [(len(l) - len(l.lstrip(" ")), l.strip()) for l in sec if re.match(r"^\s*[-*•]\s+", l)]
    picked: list[str] = []
    # 1순위: '즉시' 상위 항목 아래의 하위 항목, 없으면 그 항목 자체(콜론 뒤 내용)
    for i, (ind, text) in enumerate(bullets):
        if "즉시" not in text:
            continue
        children = []
        for ind2, t2 in bullets[i + 1:]:
            if ind2 <= ind:
                break
            children.append(t2)
        if children:
            picked.extend(children)
        else:
            body = text.split(":", 1)[1] if ":" in text else text
            body = re.sub(r"^\s*\*\*\s*", "", body)
            if _plain(body):
                picked.append(body)
        break
    # 2순위: 4번 섹션의 첫 항목들
    if not picked:
        picked = [t for _, t in bullets if not re.match(r"^[-*•]\s*\*\*[^*]+\*\*\s*:?\s*$", t)]
    out = []
    for t in picked:
        p = _plain(t)
        if p and p not in out and not p.endswith(":"):
            out.append(p)
        if len(out) >= n:
            break
    return out


def _manufacturing_glance(df: pd.DataFrame, threshold: float) -> dict:
    p_sum = float(pd.to_numeric(df["생산량"], errors="coerce").fillna(0).sum())
    d_sum = float(pd.to_numeric(df["불량수"], errors="coerce").fillna(0).sum())
    rate = d_sum / p_sum * 100 if p_sum else 0.0
    warn = rate > threshold
    headline = (f"전체 불량률 {rate:.2f}% — 관리 기준 {threshold}%를 넘었습니다" if warn
                else f"전체 불량률 {rate:.2f}% — 관리 기준 {threshold}% 이내입니다")
    metrics = [
        ("분석한 데이터", f"{len(df):,}건"),
        ("생산량 / 불량수", f"{int(p_sum):,}개 / {int(d_sum):,}개"),
        ("전체 불량률", f"{rate:.2f}% (기준 {threshold}%)"),
    ]
    problems, fixes = [], []

    if "라인" in df.columns:
        g = df.groupby("라인").agg(p=("생산량", "sum"), d=("불량수", "sum"))
        g = g[g["p"] > 0]
        g["rate"] = g["d"] / g["p"] * 100
        over = g[g["rate"] > threshold].sort_values("rate", ascending=False)
        for line, r in over.head(2).iterrows():
            problems.append(f"{line} 불량률 {r['rate']:.2f}% (기준 {threshold}%의 {r['rate'] / threshold:.1f}배)")
            fixes.append(f"{line}의 설비 상태와 작업 이력을 먼저 점검")
    if "불량유형" in df.columns and d_sum > 0:
        t = df.groupby("불량유형")["불량수"].sum().sort_values(ascending=False)
        top, share = t.index[0], t.iloc[0] / d_sum * 100
        metrics.append(("가장 많은 불량", f"{top} {int(t.iloc[0])}개 ({share:.0f}%)"))
        if share >= 40:
            problems.append(f"불량의 {share:.0f}%가 '{top}' 한 가지에 몰려 있음")
            fixes.append(f"'{top}'이 생기는 공정을 집중 점검")
    if "일자" in df.columns and len(problems) < 3:
        g = df.groupby("일자").agg(p=("생산량", "sum"), d=("불량수", "sum"))
        g = g[g["p"] > 0]
        if len(g):
            g["rate"] = g["d"] / g["p"] * 100
            day, r = g["rate"].idxmax(), g["rate"].max()
            if r > threshold:
                problems.append(f"{day} 불량률 {r:.2f}%로 가장 높음")
    if not problems:
        problems.append(f"기준({threshold}%)을 넘은 라인·유형이 없습니다")
    if not fixes:
        fixes.append("지금 수준을 유지하도록 정기 모니터링을 계속")
    return {"status": "warn" if warn else "ok", "headline": headline, "metrics": metrics[:4],
            "problems": problems[:3], "fallback_actions": fixes[:3]}


def _general_glance(df: pd.DataFrame, threshold: float, tables: dict) -> dict:
    from data_agent.report_facts import _column_issue_rows, _quality, _find  # 지연 import (순환 방지)

    rows = _column_issue_rows(tables)
    for r in rows:
        r["bad"] = r["blank"] + r["suspect"]
        r["rate"] = r["bad"] / r["base"] * 100 if r["base"] else 0.0
    over = sorted((r for r in rows if r["rate"] > threshold), key=lambda r: -r["rate"])
    blank_total = sum(r["blank"] for r in rows)
    susp_total = sum(r["suspect"] for r in rows)
    miss_txt, miss_n, _dup_txt, dup_n = _quality(tables)

    fail_n, has_result = 0, False
    _, rs = _find(tables, "결과(판정) 컬럼 상태 집계")
    if rs is not None and len(rs) and "FAIL(건)" in rs.columns:
        has_result = True
        fail_n = int(pd.to_numeric(rs["FAIL(건)"], errors="coerce").fillna(0).sum())

    warn = bool(over) or fail_n > 0
    if over:
        headline = f"기준({threshold}%)을 넘은 항목 {len(over)}개 — 먼저 확인이 필요합니다"
    elif fail_n:
        headline = f"FAIL {fail_n}건이 있습니다 — 확인이 필요합니다"
    else:
        headline = f"모든 항목이 기준({threshold}%) 이내입니다"

    metrics = [("분석한 데이터", f"{len(df):,}건"),
               ("빈칸(미기입)", f"{blank_total:,}칸"),
               ("잘못 적힌 값 의심", f"{susp_total:,}칸")]
    if has_result:
        metrics.append(("FAIL", f"{fail_n:,}건"))
    na_total = sum(r.get("na", 0) for r in rows)
    if na_total:
        metrics.append(("N/A (문제 아님)", f"{na_total:,}칸"))

    problems, fixes = [], []
    for r in over[:2]:
        kinds = []
        if r["blank"]:
            kinds.append(f"빈칸 {r['blank']}건")
        if r["suspect"]:
            kinds.append(f"잘못 적힌 값 {r['suspect']}건")
        problems.append(f"'{r['col']}' 칸: {' · '.join(kinds)} ({r['rate']:.0f}%, 기준 초과)")
        fixes.append(f"'{r['col']}' 칸의 빈칸·잘못 적힌 값 채우기 (빈칸인 TC ID는 2번 통계표 탭에 있음)")
    if fail_n:
        problems.append(f"FAIL(실패) 결과 {fail_n}건")
        fixes.append("FAIL 된 항목의 원인을 확인하고 결함 등록")
    if miss_n:
        problems.append(f"기대결과가 빠진 TC {miss_n}건")
        fixes.append("기대결과가 빠진 TC에 기대결과 작성")
    if dup_n:
        problems.append(f"중복으로 보이는 TC {dup_n}묶음 (검토 필요)")
        fixes.append("중복 의심 TC를 비교해 하나로 합치기")
    if not problems:
        top = sorted((r for r in rows if r["bad"] > 0), key=lambda r: -r["bad"])
        if top:
            r = top[0]
            problems.append(f"'{r['col']}' 칸 빈칸·잘못 적힌 값 {r['bad']}건 (기준 이내)")
            fixes.append(f"여유가 있을 때 '{r['col']}' 칸 보완")
        else:
            problems.append("눈에 띄는 문제가 없습니다")
    if not fixes:
        fixes.append("지금 상태를 유지하고, 새 데이터가 오면 같은 방식으로 점검")
    return {"status": "warn" if warn else "ok", "headline": headline, "metrics": metrics,
            "problems": problems[:3], "fallback_actions": fixes[:3]}


def build_glance(df: pd.DataFrame, threshold: float, report: str = "", tables: dict | None = None) -> dict:
    """
    반환: status('ok'|'warn'), headline, metrics[(이름, 값)], problems[str], actions[str], actions_by_ai(bool)
    """
    from data_agent.excel_exporter import build_korean_stat_tables, is_manufacturing_df

    if df is None or len(df) == 0:
        return {"status": "ok", "headline": "분석할 데이터가 없습니다", "metrics": [], "problems": [],
                "actions": [], "actions_by_ai": False}
    if is_manufacturing_df(df):
        g = _manufacturing_glance(df, threshold)
    else:
        if tables is None:
            tables = build_korean_stat_tables(df, threshold=threshold)
        g = _general_glance(df, threshold, tables)
    ai_actions = extract_actions(report)
    g["actions"] = ai_actions or g["fallback_actions"]
    g["actions_by_ai"] = bool(ai_actions)
    return g


def strip_verdict_banner(report: str) -> str:
    """리포트 맨 앞의 판정 배너(> **…**) 를 뗀다. 판정은 한눈에 보기 맨 위에 한 번만 보여 준다."""
    return re.sub(r"^\s*>\s*\*\*.*?\*\*\s*\n+", "", str(report or ""), count=1)


def glance_to_lines(g: dict) -> list[tuple[str, list[str]]]:
    """엑셀·워드용: [(제목, [줄…]), …]"""
    return [
        ("① 분석 결과 요약", [g["headline"]] + [f"{k}: {v}" for k, v in g["metrics"]]),
        ("② 주요 문제", g["problems"] or ["없음"]),
        ("③ 개선할 부분" + (" (AI 제안)" if g.get("actions_by_ai") else ""), g["actions"] or ["없음"]),
    ]


def _sql_filters(q: str, df: pd.DataFrame) -> bool:
    """1번 '말로 조회하기'에서 실제로 조건이 걸리는 질문인지 확인 (전체 조회로 끝나는 예시는 빼기)"""
    from data_agent.ui.chatflow import build_smart_sql  # 지연 import (순환 방지)

    try:
        return build_smart_sql(q, df, "t").strip().rstrip(";").strip() != "SELECT * FROM t"
    except Exception:
        return False


def suggest_queries(df: pd.DataFrame, n: int = 3) -> list[str]:
    """
    올린 데이터에 맞는 1번 조회 예시. (피드백: 생산 데이터인데 'Procedure 미기입' 같은 TC 예시가 나옴)
    실제로 조건이 걸리는 예시만 남긴다.
    """
    from data_agent.excel_exporter import is_manufacturing_df, find_result_columns

    if df is None or len(df) == 0:
        return []
    cols = [c for c in df.columns if str(c) not in _SKIP_COLS]
    cand: list[str] = []
    if is_manufacturing_df(df):
        if "라인" in df.columns:
            g = df.groupby("라인").agg(p=("생산량", "sum"), d=("불량수", "sum"))
            g = g[g["p"] > 0]
            if len(g):
                cand.append(str((g["d"] / g["p"]).idxmax()))
        if "불량유형" in df.columns:
            t = df.groupby("불량유형")["불량수"].sum().sort_values(ascending=False)
            if len(t):
                cand.append(str(t.index[0]))
        for c in ("시간대", "주차"):
            if c in df.columns:
                vc = df[c].dropna().astype(str).value_counts()
                if len(vc) > 1:
                    cand.append(str(vc.index[-1]))
                    break
    else:
        try:
            res_cols = find_result_columns(df) or []
        except Exception:
            res_cols = []
        if res_cols:
            cand.append("Fail 조회해줘")
        # 빈칸이 많은 칸 순서로 'X 미기입'
        blanks = []
        for c in cols:
            s = df[c]
            n_blank = int(s.isna().sum() + (s.astype(str).str.strip().isin(["", "-"]) & s.notna()).sum())
            if n_blank:
                blanks.append((n_blank, str(c)))
        for _, c in sorted(blanks, reverse=True)[:2]:
            cand.append(f"{c} 미기입")
        # 분류 칸(값 종류 2~10개)의 가장 많은 값
        for c in cols:
            vc = df[c].dropna().astype(str).str.strip()
            vc = vc[vc.str.len().between(1, 15)].value_counts()
            # 분류 칸만: 값 종류가 적고, 가장 많은 값이 2번 이상 반복 (Title·Description 같은 서술형 칸 제외)
            if 2 <= len(vc) <= 10 and int(vc.iloc[0]) >= 2 and vc.sum() >= len(df) * 0.5:
                cand.append(str(vc.index[0]))
                break
    if not is_manufacturing_df(df):
        for c in ("Procedure", "Expected Result", "기대결과", "Precondition"):
            if c in df.columns:
                cand.append(f"{c} 미기입")
    cand.append("상위 30건" if len(df) > 30 else "상위 10건")
    out = []
    for q in cand:
        if q not in out and _sql_filters(q, df):
            out.append(q)
        if len(out) >= n:
            break
    return out


_FILE_NOISE = re.compile(
    r"(?i)\b(sample|example|test\s*cases?|testcase|tc|srs|data|v?\d+(\.\d+)*|copy|final|최종|샘플형식|샘플|예제|형식)\b"
)


def topic_from_filename(name: str) -> str:
    """'sample_배민 TC.xlsx' -> '배민', 'sample_gallery_TestCase_example.xlsx' -> 'gallery'"""
    stem = re.sub(r"(?i)\.(xlsx|xlsm|xls|csv|docx|doc|hwp|txt)(?![A-Za-z]).*$", "", str(name or ""))
    stem = re.sub(r"[_\-()\[\]]+", " ", stem)
    stem = _FILE_NOISE.sub(" ", stem)
    words = [w for w in stem.split() if len(w) >= 2]
    return " ".join(words[:2])


def build_news_keywords(df: pd.DataFrame, file_name: str = "", threshold: float = 50.0) -> str:
    """
    연관 뉴스·자료 검색어: 주제 + 분야 + 이슈 낱말 2~4개. (피드백: 파일명·확장자를 그대로 넣으면 검색 결과 0건)
    """
    from data_agent.excel_exporter import is_manufacturing_df

    if df is not None and "파일명" in df.columns and len(df):
        file_name = str(df["파일명"].iloc[0])
    topic = topic_from_filename(file_name)
    words: list[str] = [topic] if topic else []
    if df is not None and len(df) and is_manufacturing_df(df):
        words.append("제조")
        if "불량유형" in df.columns:
            t = df.groupby("불량유형")["불량수"].sum().sort_values(ascending=False)
            if len(t):
                words.append(str(t.index[0]))
        words.append("불량 원인")
    else:
        if df is not None:
            for c in ("Domain", "Sub System", "Category", "App"):
                if c in df.columns:
                    v = [str(x) for x in df[c].dropna().astype(str).unique() if str(x).strip() not in ("", "-")]
                    if v and v[0] not in words:
                        words.append(v[0])
                    break
        words.append("앱" if topic and re.search(r"[A-Za-z가-힣]", topic) else "소프트웨어")
        words.append("오류")
    out = []
    for w in words:
        if w and w not in out:
            out.append(w)
    return " ".join(out[:4])
