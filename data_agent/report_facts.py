# data_agent/report_facts.py
"""
리포트 1·2번 섹션(현황·분포)을 코드로 작성하고, 3·4번을 쓸 LLM에게 줄 '확정 사실'을 만드는 모듈.

배경 (2026-12-09 서버 실측, llama3.1 8B):
- 프롬프트 목차의 지시문('…건수·비중 지적', '…형식으로 한 가지씩')을 그대로 출력에 베낌
- '|' 구분 집계표 행(카테고리 구분 | 건수 | 비중 …)을 그대로 붙여 넣음
- Priority 분포 표가 있는데 '분류 컬럼 없음'이라고 쓰거나, 0건 유형의 대책을 씀
-> 숫자만 옮기는 1·2번은 코드가 정확히 쓰고, 해석이 필요한 3·4번만 LLM이 쓰도록 분리.
"""
from __future__ import annotations

import re

import pandas as pd

from data_agent.excel_exporter import RESULT_STATUS_ORDER

_SKIP_COLS = {"파일명", "시트명"}


def _find(tables: dict, needle: str):
    return next(((k, v) for k, v in tables.items() if needle in k), (None, None))


def _pct(n: int, base: int) -> str:
    return f"{n / base * 100:.1f}%" if base else "0.0%"


def _clean_group(name) -> str:
    s = re.sub(r"^[^\w\[(가-힣]+", "", str(name)).strip()  # 📁 등 앞쪽 기호 제거
    return s.replace("[", "").replace("]", "").replace(" 관련 항목", " 관련")


def _first_items(text, n: int = 2) -> str:
    s = re.sub(r"\s*외\s*\d+건\s*$", "", str(text))
    parts = [p.strip() for p in s.split(", ") if p.strip()]
    out = ", ".join(parts[:n])
    return out[:70] + ("…" if len(out) > 70 else "")


def _column_issue_rows(tables: dict) -> list[dict]:
    """작성 현황 표 -> 컬럼별 미기입·오기 의심 건수와 대상 행 수"""
    _, st = _find(tables, "전체 컬럼별 데이터 작성 현황")
    if st is None or len(st) == 0:
        return []
    base_col = next((c for c in st.columns if str(c).startswith("대상 행 수")), "전체 행 수")
    susp_col = next((c for c in st.columns if str(c).startswith("오기 의심")), None)
    rows = []
    for _, r in st.iterrows():
        name = str(r["컬럼(항목)명"])
        if name in _SKIP_COLS:
            continue
        rows.append({
            "col": name,
            "base": int(r.get(base_col, 0) or 0),
            "blank": int(r.get("미기재/빈칸(건)", 0) or 0),
            "suspect": int(r.get(susp_col, 0) or 0) if susp_col else 0,
            "na": int(r.get("N/A 기재(건, 결함 아님)", 0) or 0),
        })
    return rows


def _fmt_top(rows: list[dict], key: str, threshold: float, top_n: int = 5) -> str:
    hit = sorted((r for r in rows if r[key] > 0), key=lambda r: -r[key])
    if not hit:
        return "0건 (전 컬럼)"
    items = []
    for r in hit[:top_n]:
        rate = r[key] / r["base"] * 100 if r["base"] else 0.0
        # 기준 이내도 명시: llama3.1이 표시 없는 27.0%·6.3%까지 '기준 50% 초과'로 쓰던 문제 (12/9 서버 실측)
        flag = f", 🚨 기준 {threshold}% 초과" if rate > threshold else ", 기준 이내"
        items.append(f"{r['col']} {r[key]}건 ({rate:.1f}%{flag})")
    more = f" 외 {len(hit) - top_n}개 컬럼" if len(hit) > top_n else ""
    return ", ".join(items) + more


def _result_line(tables: dict) -> str:
    _, rs = _find(tables, "결과(판정) 컬럼 상태 집계")
    if rs is None or len(rs) == 0:
        _, chk = _find(tables, "결과(판정) 컬럼 확인")
        return "결과(PASS/FAIL) 칸이 없는 TC 절차서 양식이라 FAIL 판정 불가" if chk is not None else ""
    parts = []
    for _, r in rs.iterrows():
        cnts = [f"{k} {int(r.get(f'{k}(건)', 0))}건" for k in RESULT_STATUS_ORDER
                if int(r.get(f"{k}(건)", 0)) > 0 or k in ("PASS", "FAIL")]
        parts.append(f"{r['결과 컬럼']}: " + ", ".join(cnts))
    return " / ".join(parts)


def _quality(tables: dict) -> tuple[str, int, str, int]:
    """(기대결과 누락 문장, 건수, 중복 의심 문장, 묶음 수)"""
    k1, t1 = _find(tables, "TC 품질 점검①")
    k2, t2 = _find(tables, "TC 품질 점검②")
    miss_txt, miss_n, dup_txt, dup_n = "", 0, "", 0
    if k1:
        m = re.search(r"\((\d+)건\)", k1)
        miss_n = int(m.group(1)) if m else 0
        if miss_n and t1 is not None and "TC ID" in t1.columns:
            ids = t1["TC ID"].astype(str).tolist()
            miss_txt = f"{miss_n}건 ({', '.join(ids[:8])}{' 외' if miss_n > 8 else ''})"
        elif t1 is not None and "결과" in t1.columns:
            miss_txt = str(t1["결과"].iloc[0])
        else:
            miss_txt = f"{miss_n}건"
    if k2:
        m = re.search(r"\((\d+)묶음", k2)
        dup_n = int(m.group(1)) if m else 0
        if dup_n and t2 is not None and "TC ID 묶음" in t2.columns:
            groups = [f"[{g}]" for g in t2["TC ID 묶음"].astype(str).tolist()[:5]]
            dup_txt = f"{dup_n}묶음 {' '.join(groups)}{' 외' if dup_n > 5 else ''} (확정 아님, 검토 필요)"
        else:
            dup_txt = "0묶음"
    return miss_txt, miss_n, dup_txt, dup_n


def _distribution_lines(tables: dict, threshold: float) -> list[str]:
    lines = []
    for k, v in tables.items():
        m = re.search(r"\[(.+?)\] 항목별 분포 집계", k)
        if not m or v is None or len(v) == 0:
            continue
        col = m.group(1)
        name_col = v.columns[0]
        v = v.copy()
        v[name_col] = v[name_col].map(lambda x: "(빈칸)" if str(x).strip() in ("", "nan", "None", "<NA>") else x)
        if set(v[name_col].astype(str)) == {"(빈칸)"}:
            continue  # 전부 빈 컬럼(예: 미실행 TC의 Actual Result)은 분포가 아님
        items = []
        for _, r in v.head(6).iterrows():
            share = float(str(r.get("비중(%)", "0")).rstrip("%") or 0)
            mark = " 🎯" if share >= threshold else ""
            items.append(f"{r[name_col]} {int(r['건수(건)'])}건 ({share:.1f}%){mark}")
        more = f" 외 {len(v) - 6}종" if len(v) > 6 else ""
        lines.append(f"  - {col}: " + ", ".join(items) + more)
    return lines


def _scenario_groups(tables: dict) -> tuple[str | None, pd.DataFrame | None]:
    for k, v in tables.items():
        m = re.search(r"\[(.+?)\] 유사 주제별 자동 그룹핑 집계", k)
        if m and v is not None and len(v) > 0:
            return m.group(1), v
    return None, None


def build_report_facts(tables: dict, df: pd.DataFrame, verdict: str, threshold: float) -> dict:
    """
    반환:
      fixed_sections: 리포트 1·2번 섹션 마크다운 (코드 작성, 숫자 정확)
      issue_brief:    3·4번을 쓸 LLM에게 줄 확정 사실 (줄 단위)
      measure_types:  근본 대책을 써야 하는 유형(1건 이상)
      zero_types:     0건이라 대책을 쓰면 안 되는 유형
    """
    rows = _column_issue_rows(tables)
    total = len(df)
    blank_txt = _fmt_top(rows, "blank", threshold)
    susp_txt = _fmt_top(rows, "suspect", threshold)
    na_total = sum(r["na"] for r in rows)
    result_txt = _result_line(tables)
    miss_txt, miss_n, dup_txt, dup_n = _quality(tables)

    # ---- 1번 섹션
    sheet_txt = ""
    if "시트명" in df.columns and df["시트명"].nunique() > 1:
        vc = df["시트명"].astype(str).value_counts(sort=False)
        sheet_txt = " (시트: " + ", ".join(f"{s} {n}건" for s, n in vc.items()) + ")"
    cols = [str(c) for c in df.columns if str(c) not in _SKIP_COLS]
    cols_txt = ", ".join(cols[:16]) + (f" 외 {len(cols) - 16}개" if len(cols) > 16 else "")
    m = re.search(r"기준 초과 항목 감지: (.*?)(?: \(미실행|$)", verdict or "")
    if verdict.startswith("🚨") and m:
        verdict_txt = f"🚨 기준 {threshold}% 초과 — {m.group(1)}"
    elif verdict.startswith("🚨"):
        verdict_txt = verdict
    else:
        verdict_txt = f"✅ 모든 컬럼이 기준 {threshold}% 이내"

    s1 = [
        f"### 1. 전체 데이터 현황 (사내 기준 {threshold}%)",
        f"- **전체 조회 건수**: {total}건{sheet_txt}",
        f"- **주요 컬럼 구성**: {cols_txt}",
        f"- **미기입(공란)**: {blank_txt}",
        f"- **잘못 적힌 값(오기 의심: '-'·특수문자·한 글자)**: {susp_txt}",
    ]
    if result_txt:
        s1.append(f"- **결과(판정) 상태**: {result_txt}")
    if na_total:
        s1.append(f"- **N/A 기재**: {na_total}건 (의도적 기재로 결함 아님)")

    # ---- 2번 섹션
    s2 = ["", "### 2. 항목별 분포와 비슷한 TC 묶음"]
    dist = _distribution_lines(tables, threshold)
    if dist:
        s2.append("- **분류 컬럼별 분포**:")
        s2.extend(dist)
    else:
        s2.append("- **분류 컬럼별 분포**: 분류 컬럼 없음 (Priority·Category 같은 분류 칸이 없는 양식)")
    g_col, g_df = _scenario_groups(tables)
    group_brief = ""
    test_targets: list[dict] = []
    if g_df is not None:
        s2.append(f"- **비슷한 TC 묶음 ({g_col} 낱말 기준 상위 묶음)**:")
        for _, r in g_df.head(5).iterrows():
            s2.append(f"  - {_clean_group(r['주제/분류 그룹'])} {int(r['건수'])}건 ({float(r['비중(%)']):.1f}%): "
                      f"예) {_first_items(r.get('포함된 상세 항목', ''))}")
        named = g_df[~g_df["주제/분류 그룹"].astype(str).str.contains("기타")]
        named = named if len(named) else g_df
        top, low = named.iloc[0], named.iloc[-1]
        group_brief = (f"가장 큰 묶음 {_clean_group(top['주제/분류 그룹'])} {int(top['건수'])}건 ({float(top['비중(%)']):.1f}%), "
                       f"가장 작은 묶음 {_clean_group(low['주제/분류 그룹'])} {int(low['건수'])}건 ({float(low['비중(%)']):.1f}%), "
                       f"묶음 수 {len(g_df)}개")
        # 예외 테스트 예시를 코드로 만들 때 쓸 대상: 가장 작은 묶음(보강 후보) → 가장 큰 묶음 → 두 번째 묶음 순
        picks = [low, top] + ([named.iloc[1]] if len(named) > 2 else [])
        for r in picks:
            items = [p.strip() for p in re.sub(r"\s*외\s*\d+건\s*$", "", str(r.get("포함된 상세 항목", ""))).split(", ") if p.strip()]
            if items:
                test_targets.append({"group": _clean_group(r["주제/분류 그룹"]), "item": items[0][:40], "items": [i[:40] for i in items[:5]]})

    # ---- 3·4번용 확정 사실
    measure, zero = [], []
    blank_cols = [r for r in sorted(rows, key=lambda r: -r["blank"]) if r["blank"] > 0]
    susp_cols = [r for r in sorted(rows, key=lambda r: -r["suspect"]) if r["suspect"] > 0]
    (measure if blank_cols else zero).append("미기입")
    (measure if susp_cols else zero).append("오기 의심")
    if miss_txt:
        (measure if miss_n else zero).append("기대결과 누락")
    if dup_txt:
        (measure if dup_n else zero).append("중복 의심")

    brief = [
        f"- 전체 {total}건{sheet_txt}, 사내 기준 {threshold}%",
        f"- 판정: {verdict_txt}",
        f"- 미기입: {blank_txt}",
        f"- 오기 의심: {susp_txt}",
    ]
    if result_txt:
        brief.append(f"- 결과(판정): {result_txt}")
    if miss_txt:
        brief.append(f"- 기대결과 누락 TC: {miss_txt}")
    if dup_txt:
        brief.append(f"- 중복 의심 TC: {dup_txt}")
    if group_brief:
        brief.append(f"- 시나리오 묶음: {group_brief}")
    targets = []
    if blank_cols:
        targets.append("미기입 " + ", ".join(f"{r['col']} {r['blank']}건" for r in blank_cols[:3]))
    if susp_cols:
        targets.append("오기 의심 " + ", ".join(f"{r['col']} {r['suspect']}건" for r in susp_cols[:3]))
    if miss_n:
        targets.append(f"기대결과 누락 {miss_txt}")
    if dup_n:
        targets.append(f"중복 의심 {dup_txt}")
    brief.append("- 즉시 조치 대상: " + (" / ".join(targets) if targets else "없음"))

    return {
        "fixed_sections": "\n".join(s1 + s2),
        "issue_brief": "\n".join(brief),
        "measure_types": measure,
        "zero_types": zero,
        "blank_cols": [r["col"] for r in blank_cols[:3]],
        "suspect_cols": [r["col"] for r in susp_cols[:3]],
        "test_targets": test_targets,
        "group_low": test_targets[0]["group"] if test_targets else "",
        "group_top": test_targets[1]["group"] if len(test_targets) > 1 else "",
        # 숫자 검증 노드(verifier_node)가 AI 리포트의 숫자를 대조할 정답표
        "verify": {
            "total": total,
            "columns": {r["col"]: {k: r[k] for k in ("blank", "suspect", "base", "na")} for r in rows},
            "blank_total": sum(r["blank"] for r in rows),
            "suspect_total": sum(r["suspect"] for r in rows),
            "miss_n": miss_n if miss_txt else None,
            "dup_n": dup_n if dup_txt else None,
        },
    }
