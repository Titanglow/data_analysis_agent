# data_agent/nodes/reporter_node.py
import re
from typing import Any
from langchain_core.runnables import RunnableConfig
from data_agent.llm import call_llm, is_llm_failure


def _is_tc_dataset(data_summary: str, question: str) -> bool:
    """
    TC(테스트케이스) 데이터 여부 판정.
    - data_summary 전체에는 '미기입 TC ID 전수 명단' 같은 고정 문구가 항상 들어 있어서
      전체를 스캔하면 제조 데이터도 무조건 TC로 판정됨 -> '[실제 존재하는 컬럼 목록]' 줄만 검사.
    - 'tc'는 부분문자열(match, batch, etc ...)로 쓰면 오탐이 많으므로 영문 단어 경계로만 매칭.
    """
    column_line = ""
    for line in str(data_summary).splitlines():
        if line.startswith("[실제 존재하는 컬럼 목록]"):
            column_line = line
            break
    scope = column_line if column_line else str(data_summary)
    combined = f"{scope} {question}".lower()

    tc_keywords = [
        "procedure", "pass/fail", "criteria", "actual result",
        "precondition", "pre-condition", "sub system", "test type",
        "priority", "test technique", "execution status", "not run",
        "auto_rtc", "rtc-", "domain", "mfc dd", "_polarion",
    ]
    if any(k in combined for k in tc_keywords):
        return True
    return re.search(r"(?<![a-z])tc(?![a-z])", combined) is not None


def _convert_markdown_table_lines(text: str) -> str:
    out_lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("|") and stripped.endswith("|") and stripped.count("|") >= 3:
            cells = [c.strip() for c in stripped.strip("|").split("|") if c.strip()]
            if not cells or all(re.match(r"^[:\-]+$", c) for c in cells):
                continue
            header_joined = " ".join(cells)
            if "구분" in header_joined and ("건수" in header_joined or "비중" in header_joined):
                continue
            if len(cells) >= 3 and re.match(r"^\d+$", cells[1]) and "%" in cells[2]:
                merged_head = f"- **{cells[0]}**: {cells[1]}건 ({cells[2]})"
                rest = " — ".join(cells[3:])
                out_lines.append(f"{merged_head} | {rest}" if rest else merged_head)
            else:
                out_lines.append("- " + " | ".join(cells))
        else:
            out_lines.append(line)
    return "\n".join(out_lines)


def _strip_dumped_sample_rows(text: str) -> str:
    """
    Groq 등이 4번 섹션 뒤에 '5. 상세 행 샘플 데이터', '6. 상세 행 샘플 데이터 (상위 40건)' 등을 붙이며
    TC-001, TC-002 원본 행을 줄줄이 복사하다가 끊기는 현상을 원천 제거합니다.
    """
    lines = text.splitlines()
    kept_lines = []
    in_sec_4 = False

    for line in lines:
        s = line.strip()
        if re.match(r"^(?:#+\s*)?4\.\s*", s):
            in_sec_4 = True

        # 5번 이상 섹션 제목이나 '상세 행 샘플 데이터' 제목이 등장하면 그 즉시 뒤쪽을 모두 잘라냄!
        if re.match(r"^(?:#+\s*)?[5-9]\.\s*", s) or "상세 행 샘플 데이터" in s or "상세 행 데이터" in s:
            break

        # 4번 섹션 이후에 '- TC-001' 처럼 개별 원본 행을 덤프하기 시작하면 중단
        if in_sec_4 and re.match(r"^[-*•]\s*TC-\d{3,}", s):
            break

        kept_lines.append(line)

    return "\n".join(kept_lines).strip()


def _sanitize_report_format(text: str, has_color_cells: bool = False) -> str:
    if not text:
        return ""

    # 1. 불필요한 5~6번 샘플 데이터 덤프 구간 먼저 제거
    cleaned = _strip_dumped_sample_rows(text)
    cleaned = _convert_markdown_table_lines(cleaned)
    cleaned = re.sub(r"<br\s*/?>\s*-\s*", ", ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"<br\s*/?>", ", ", cleaned, flags=re.IGNORECASE)

    cleaned = re.sub(
        r"-\s*구분\s*/\s*관리\s*영역\s*건수\s*및\s*비중\(%\)\s*주요\s*시나리오\s*/\s*대표\s*항목.*?핵심\s*관리\s*포인트\s*",
        "- ",
        cleaned,
    )

    cleaned = re.sub(
        r"([A-Za-z가-힣_]+?)(\d{1,4})(100|\d{1,2}(?:\.\d+)?)%",
        r"**\1**: \2건 (\3%) — ",
        cleaned,
    )

    cleaned_lines = []
    for line in cleaned.splitlines():
        s = line.strip()
        if s in ["•", "-", "*", "▶", "• ▶"]:
            continue
        if re.search(r"manual\s*:?\s*0건?\s*\(?0%?\)?.*수동\s*테스트는\s*없습니다", s, flags=re.IGNORECASE):
            continue
        if s in ["- 수동 테스트는 없습니다.", "수동 테스트는 없습니다."]:
            continue
        if not has_color_cells:
            line = re.sub(r"\(?🔴\s*빨강(?:/🟡\s*노랑)?\s*배경(?:셀)?\)?", "", line)
            line = re.sub(r"주의\s*표시\(🔴빨강\)로\s*분류된\s*항목이\s*있으므로,?\s*", "", line)
            if re.search(r"(?:빨강|노랑|배경셀|색상\s*강조).*0\s*건", line):
                continue
        cleaned_lines.append(line)

    return "\n".join(cleaned_lines).strip()


_MEASURE_TYPES = ("미기입", "오기 의심", "기대결과 누락", "중복 의심")


def _drop_zero_type_measures(report_text: str, data_summary: str, allowed_types: list | None = None) -> str:
    """
    4번 '근본 대책'에서 0건인 문제 유형의 대책을 지움.
    소형 모델이 '0건인 유형은 쓰지 말라'는 지시를 무시하고 기대결과 누락·중복 의심 대책을 습관적으로 적어서,
    [핵심 숫자]의 '근본 대책 대상 유형'에 없는 유형은 코드로 걸러냄.
    """
    if allowed_types is not None:
        allowed = set(allowed_types)
    else:
        m = re.search(r"근본 대책 대상 유형: ([^/\n]+)", data_summary or "")
        if not m:
            return report_text
        allowed = {x.strip() for x in m.group(1).split(",")}
    banned = [t for t in _MEASURE_TYPES if t not in allowed]
    if not banned:
        return report_text

    def _starts_banned(seg: str) -> bool:
        s = re.sub(r"^[\s\-*•·]*(\*\*)?", "", seg)
        return any(s.startswith(b) for b in banned) and ("→" in s or "->" in s or ":" in s)

    out, in_sec4 = [], False
    for line in report_text.splitlines():
        if line.lstrip().startswith("#"):
            in_sec4 = "4." in line
        if in_sec4:
            if _starts_banned(line):
                continue
            if "근본 대책" in line and ("→" in line or "->" in line):
                head, sep, body = line.partition(":") if ":" in line else ("", "", line)
                segs = [s for s in re.split(r"[,;] (?=\S)", body) if not _starts_banned(s)]
                line = (head + sep + ", ".join(segs)) if segs else line
        out.append(line)
    return "\n".join(out)


def _strip_prompt_echo(report_text: str, guide_lines: list[str]) -> str:
    """
    소형 모델이 작성 지침 문장을 출력에 그대로 베끼는 문제 대응:
    지침 문장(마침표 단위 12자 이상)이 출력에 그대로 있으면 지우고, 한 줄 안에서 같은 구절이 반복되면 한 번만 남김.
    """
    phrases = set()
    for g in guide_lines:
        g = re.sub(r"^\s*\d+\.\s*", "", g)
        g = re.sub(r"^[^:]{2,30}:\s*", "", g)  # 앞의 '항목명:' 제거
        # 문장·절 단위(마침표, 쉼표, 괄호)로 잘라 부분만 베낀 경우도 지움
        for piece in re.split(r"(?<=[.다])\s+|[()]|,\s+", g):
            piece = piece.strip(" .,")
            for cand in (piece, re.sub(r"\s*\S*십시오$", "", piece)):  # '…쓰십시오'를 빼고 베낀 경우
                if len(cand) >= 10:
                    phrases.add(cand)
    out = []
    for line in report_text.splitlines():
        for ph in sorted(phrases, key=len, reverse=True):
            if ph in line:
                line = line.replace(ph, "")
        line = re.sub(r"\(\s*\)", "", line)
        line = re.sub(r":\s*[.,]\s*", ": ", line)
        # 같은 구절 반복 제거 ('A: 대책, A: 대책')
        if ":" in line:
            head, sep, body = line.partition(":")
            segs, seen = [], set()
            for s in re.split(r",\s+", body):
                key = s.strip()
                if key and key in seen:
                    continue
                seen.add(key)
                segs.append(s)
            line = head + sep + ", ".join(segs)
        indent = re.match(r"^[ \t]*", line).group(0)  # 하위 목록 들여쓰기는 유지
        line = indent + re.sub(r"[ \t]{2,}", " ", line[len(indent):]).rstrip()
        if re.fullmatch(r"\s*[-*]\s*", line):
            continue
        out.append(line)
    return "\n".join(out)


def measure_hints(facts: dict) -> dict:
    """유형별 근본 대책 기본 방향 (프롬프트 참고용 + 모델이 모든 유형에 같은 문장을 쓴 경우 대체용)"""
    blank = ", ".join(facts.get("blank_cols") or []) or "미기입 컬럼"
    susp = ", ".join(facts.get("suspect_cols") or []) or "해당 컬럼"
    return {
        "미기입": f"TC 양식에서 {blank}을(를) 필수 칸으로 지정하고, 등록·리뷰 시 빈칸 검사를 거치도록 작성 가이드 정비",
        "오기 의심": f"{susp}에 '-'·특수문자·한 글자 입력을 금지하는 작성 규칙을 가이드에 명시하고 리뷰 시 점검",
        "기대결과 누락": "TC 리뷰 체크리스트에 '절차마다 기대결과가 있는지' 항목을 추가해 등록 전 확인",
        "중복 의심": "신규 TC 등록 전 유사 TC 검색(이 도구의 중복 점검)을 거치고, 중복 확인 시 기존 TC로 통합",
    }


def _fix_repeated_section4(report_text: str, facts: dict) -> str:
    """
    4번 섹션 정리 (12/9 서버 실측 llama3.1):
    - '즉시 조치' 아래에 같은 내용을 '즉시 조치:' 접두어만 붙여 두 번 쓰는 문제 -> 같은 내용 줄은 한 번만
    - 근본 대책을 모든 유형에 똑같은 문장으로 쓰는 문제 -> 같은 문장이 2개 이상이면 유형별 기본 대책으로 대체
    """
    hints = measure_hints(facts)
    lines = report_text.splitlines()
    sec4 = next((i for i, l in enumerate(lines) if re.match(r"^#+\s*4\.", l.strip())), None)
    if sec4 is None:
        return report_text

    def _content(line: str) -> str:
        s = re.sub(r"^[\s\-*•]+", "", line)
        s = re.sub(r"^\**[^:：]{1,20}\**\s*[:：]\s*", "", s)  # 앞의 '라벨:' 제거
        return re.sub(r"[\s*]+", " ", s).strip(" .")

    out, seen = lines[:sec4], set()
    type_lines = {}
    for line in lines[sec4:]:
        c = _content(line)
        m = re.match(r"^(\s*[-*•]\s*\**)(미기입|오기 의심|기대결과 누락|중복 의심)(\**\s*[:：→]\s*)(.*)$", line)
        if not m and line.lstrip().startswith(("-", "*", "•")) and len(c) >= 8:
            if c in seen:
                continue
            seen.add(c)
        if m:
            type_lines.setdefault(re.sub(r"\s+", " ", m.group(4)).strip(" ."), []).append(len(out))
        out.append(line)
    for text, idxs in type_lines.items():
        if len(idxs) >= 2 and text:
            for i in idxs:
                m = re.match(r"^(\s*[-*•]\s*\**)(미기입|오기 의심|기대결과 누락|중복 의심)(\**\s*[:：→]\s*)", out[i])
                out[i] = f"{m.group(1)}{m.group(2)}{m.group(3)}{hints[m.group(2)]}"
    return "\n".join(out)


# 12/28 서버 실측(llama3.1, 배민 TC): '검증 편중' 항목에 실제 제안 대신 작성 지침을 풀어 쓴 문장만 남음
# ("…판단하고, 보강할 경계값·예외 테스트를 제안합니다", "경계값: …뜻합니다") -> 지침 풀어쓰기 줄은 지우고,
# 기능 + 입력 조건 형태의 예시가 하나도 없으면 시나리오 묶음의 실제 TC 이름으로 코드가 예시를 채움
_BIAS_ECHO = re.compile(
    r"(제안합니다|제안하십시오|뜻합니다|판단하고|판단하십시오|판단합니다|기능 이름\s*\+\s*입력|입력값의 경계|"
    r"입력 조건\(빈 값|2~3개|묶음 건수가 아니라|최소·최대값, 권한 거부|입력 조건이 빈 값일 때|^\s*[-*•]\s*기능\s*[:：]\s*\S+\s*관련\s*$)"
)
_TEST_CONDITIONS = [
    (("검색", "찾기"), "빈 검색어 · 특수문자만 입력"),
    (("조회", "이동", "접속", "보기"), "없는 문서·페이지 요청 · 로딩 중 네트워크 끊김"),
    (("삭제",), "마지막 남은 항목 삭제 · 삭제 중 네트워크 끊김"),
    (("결제", "주문", "쿠폰", "적용", "포인트"), "만료된 쿠폰 · 결제 중 네트워크 끊김"),
    (("로그인", "인증", "비밀번호"), "잘못된 비밀번호 연속 입력 · 만료된 세션"),
    (("등록", "작성", "입력", "추가", "담기"), "필수 값 빈칸 · 최대 글자 수 초과"),
    (("변경", "수정", "설정", "선택"), "변경 중 앱 종료 · 허용 범위 밖 값"),
]


def _test_condition(item: str) -> str:
    for keys, cond in _TEST_CONDITIONS:
        if any(k in item for k in keys):
            return cond
    return "네트워크 끊김 · 권한 거부 상태"


def _fix_bias_section(report_text: str, facts: dict) -> str:
    lines = report_text.splitlines()
    start = next((i for i, l in enumerate(lines) if "검증 편중" in l and "보완 관점" in l), None)
    if start is None:
        return report_text
    end = start + 1
    while end < len(lines):
        s = lines[end].strip()
        if s.startswith("#") or re.match(r"^[-*•]\s*\*\*", s) and not lines[end].startswith((" ", "\t")):
            break
        end += 1
    head = lines[start]
    # 제목 줄 뒤에 붙은 내용에서도 지침 풀어쓰기 문장은 지움
    if ":" in head and _BIAS_ECHO.search(head.split(":", 1)[1]):
        head = head.split(":", 1)[0] + ":"
    body = [l for l in lines[start + 1:end] if not _BIAS_ECHO.search(l)]
    body = [l for l in body if not re.fullmatch(r"\s*[-*•]?\s*(경계값|예외 테스트|편중 여부)\s*[:：]?\s*", l)]
    # 'OO 관련 + 조건'처럼 기능 대신 묶음 이름을 쓴 예시는 실제 테스트로 쓸 수 없어 지우고 코드 예시로 대체
    body = [l for l in body if not re.search(r"관련\s*['\"]?\s*\+", l)]
    body = [l for l in body if not re.fullmatch(r"\s*[-*•]\s*(예시|보강할 경계값·예외 테스트|보강할 예외 테스트)\s*[:：]?\s*", l)]
    text_now = head + "\n" + "\n".join(body)
    tail_blank = []
    while body and not body[-1].strip():
        tail_blank.append(body.pop())
    targets = facts.get("test_targets") or []
    if not re.search(r"\S\s*\+\s*\S", text_now.split(":", 1)[-1]) and targets:
        if not any("편중" in l for l in body) and facts.get("group_low"):
            body.append(f"  - 편중: '{facts.get('group_top') or '가장 큰 묶음'}'에 검증이 몰려 있고, "
                        f"'{facts['group_low']}'은 TC가 적어 보강 후보입니다.")
        body.append("  - 보강할 예외 테스트 (예시):")
        used_items, used_conds = set(), set()
        for t in targets[:3]:
            # 같은 입력 조건이 겹치지 않도록 묶음 안에서 다른 TC를 고름
            cands = [i for i in (t.get("items") or [t["item"]]) if i not in used_items]
            pick = next((i for i in cands if _test_condition(i) not in used_conds), cands[0] if cands else None)
            if not pick:
                continue
            used_items.add(pick)
            used_conds.add(_test_condition(pick))
            body.append(f"    - {pick} + {_test_condition(pick)}")
    if not any(l.strip() for l in body) and not head.split(":", 1)[-1].strip():
        body.append("  - 비슷한 TC 묶음 정보가 없어 편중 판단은 생략합니다. 기능별로 빈 값 · 최대값 · 네트워크 끊김 같은 예외 입력 TC가 있는지 확인이 필요합니다.")
    return "\n".join(lines[:start] + [head] + body + tail_blank + lines[end:])


def _ensure_complete_report(
    report_text: str,
    verdict_banner: str,
    is_tc: bool = False,
    has_color_cells: bool = False,
) -> str:
    cleaned = _sanitize_report_format(report_text, has_color_cells=has_color_cells)
    if not cleaned:
        cleaned = "⚠️ 리포트 생성 결과가 비어 있습니다."

    # 마지막 줄이 문장 중간에 끊겼으면 깔끔하게 마침표 줄까지만 유지
    # 이전: 출력 한도와 상관없이 끝 글자만 보고 잘라서, '…양식 표준화 방안'처럼 명사로 끝난 정상 마지막 줄
    #       (4번 '근본 대책')이 지워져 리포트가 잘린 것처럼 보였음 -> 실제로 출력 한도에 걸렸을 때만 정리
    hit_length_limit = "출력 길이 한도" in report_text or "답변이 중간에 끊겼을" in report_text
    if hit_length_limit and not cleaned.endswith((".", "다", "요", "함", "음", ")", "]", "%", "*")):
        last_newline = cleaned.rfind("\n")
        if last_newline > 0 and len(cleaned) - last_newline < 65:
            cleaned = cleaned[:last_newline].strip()

    if "4." not in cleaned and "조치 제안" not in cleaned:
        # 이전에는 고정된 '조치 제안' 문장을 모델 출력처럼 덧붙였음 -> 지어낸 내용이 섞이지 않도록 안내만 표시
        cleaned += (
            "\n\n> ⚠️ 모델 출력에 '4. 실무 조치 제안' 섹션이 없습니다 "
            "(출력 길이 제한으로 잘렸을 수 있음). 자동으로 내용을 채우지 않았습니다."
        )

    if verdict_banner:
        cleaned = f"> **{verdict_banner}**\n\n{cleaned}"
    return cleaned


def _threshold_rules(defect_threshold: float) -> str:
    """
    기준값 해석 규칙.
    이전 프롬프트는 '기준 초과(🚨)/기준 이상(🎯) 항목 중심으로 설명'만 지시해서,
    LLM이 작성률 100%·커버리지 100%처럼 높을수록 좋은 지표까지 '기준 50% 초과 🚨'로 잘못 판정함.
    """
    return f"""[사내 기준값 {defect_threshold}% 해석 규칙 — 반드시 준수]
- 기준값은 '문제 비율'(불량률, 미기입·빈칸 비율, 미실행/N/A 비율, FAIL 비율)의 허용 상한입니다. 문제 비율이 기준을 넘을 때만 🚨(초과)로 표시하십시오.
- 데이터 작성률, 커버리지, 통과(PASS)율처럼 높을수록 좋은 지표에는 기준값을 적용하지 말고 🚨나 '초과'라는 표현을 쓰지 마십시오. (예: 작성률 100% → '양호')
- 항목별 분포 비중(%)이 기준 이상인 것은 결함이 아니라 '비중이 큰 중점 관리 구간(🎯)'으로만 표현하십시오.
- 전체 판정(🚨/✅)은 [사내 기준 자동 판정] 결과를 그대로 따르고, 스스로 다시 판정하지 마십시오.
- ✅(기준 이내)는 '문제가 0건'이라는 뜻이 아닙니다. 미기입·오기 의심 건수는 반드시 [핵심 숫자] 줄의 값을 컬럼명과 함께 그대로 쓰십시오. [핵심 숫자]에 건수가 있는데 '0건'이나 '없음'이라고 쓰면 오류입니다.
- [결과(판정) 컬럼 확인]에 '없음'으로 나오면 결과 칸이 없는 절차서 파일입니다. 'FAIL 0건'이라고 쓰지 말고 'FAIL 판정 불가(결과 칸 없음)'라고 밝힌 뒤, 미기입 현황과 항목별 분포·구성 위주로 분석하십시오.
- N/A는 '불필요·해당없음·원복' 등을 의도적으로 기재한 값이므로 결함이나 미기입으로 보지 마십시오(건수만 참고로 언급).
- '오기 의심'은 '-'·'#'·특수문자만 쓰거나 한 글자(a, e 등)만 쓴 값입니다. 빈칸은 아니지만 TC를 진행할 수 없는 잘못된 기재이므로 미기입과 함께 조치(Jira task) 대상 이슈로 지적하되, 미기입과 구분해 '오기 의심 N건'으로 쓰십시오.
- FAIL·미실행(Not Run)·N/A·미기입(빈칸)·오기 의심은 서로 다른 상태입니다. [결과(판정) 컬럼 상태 집계]의 건수를 그대로 쓰고, 0건인 상태는 '0건'으로 명시하며, 미기입·미실행을 FAIL로 표현하지 마십시오.

[쉬운 말 규칙 — 현업 직원이 처음 읽어도 바로 이해하도록]
- 설명 문장에는 'SQL', 'RAG', 'LLM', '파이프라인', '추론', '정합성', '임계치', '커버리지 갭' 같은 기술 용어 대신 쉬운 우리말(예: 조회, 참고 문서, AI, 진행 단계, 분석, 일치 여부, 기준값, 빠진 부분)을 쓰십시오.
- 한 문장은 짧게(40자 안팎) 쓰고, '무엇이 문제인지 → 왜 문제인지 → 무엇을 하면 되는지' 순서로 쓰십시오.
- 다만 굵은 항목명, 컬럼명, TC ID, 숫자, '미기입 N건'·'오기 의심 N건' 같은 상태 이름은 바꾸지 말고 그대로 쓰십시오."""


def reporter_node(state: dict[str, Any], config: RunnableConfig | None = None) -> dict[str, Any]:
    question = state.get("question", "현재 데이터의 핵심 현황과 이상 항목, 실무 조치 제안을 정리해 줘.")
    mode = state.get("mode", "local_ollama")
    data_summary = state.get("data_summary", "")
    analysis_result = state.get("analysis_result", {})
    defect_threshold = float(state.get("defect_threshold", 1.5) or 1.5)
    prev_elapsed = float(state.get("elapsed_time", 0.0) or 0.0)

    verdict_banner = ""
    for line in data_summary.splitlines():
        if line.startswith("[사내 기준 자동 판정]:"):
            verdict_banner = line.replace("[사내 기준 자동 판정]:", "").strip()
            break

    is_tc = _is_tc_dataset(data_summary, question)
    has_color_cells = "셀 배경색(강조 표시) 위치 및 문맥별 실제 의미 분석" in data_summary

    facts = state.get("report_facts") or {}
    use_fixed = bool(is_tc and facts.get("fixed_sections") and facts.get("issue_brief"))
    guide_lines: list[str] = []

    if use_fixed:
        measure = list(facts.get("measure_types") or [])
        zero = list(facts.get("zero_types") or [])
        guide_lines = [
            "1. [확정 사실]에 있는 컬럼명·TC ID·건수·비중(%)만 쓰고, 다른 숫자나 분류 이름은 지어내지 마십시오.",
            f"2. 미기입·오기 의심 점검: 미기입이 많은 컬럼을 건수·비중과 함께 쓰고, 기준 초과 여부는 [확정 사실]의 '🚨 기준 초과'·'기준 이내' 표시를 컬럼마다 그대로 따르고(스스로 다시 판단 금지), 그 칸이 비면 TC 진행에 어떤 문제가 생기는지 설명하십시오.",
            "3. TC 내용 품질 점검: 기대결과 누락 TC와 중복 의심 TC의 건수와 ID를 쓰십시오. 0건이면 0건이라고 쓰십시오. 중복은 확정하지 말고 검토 필요로 표현하십시오.",
            "4. 검증 편중 및 예외 테스트 보완 관점: 시나리오 묶음의 큰 묶음과 작은 묶음을 근거로 편중 여부를 판단하고, 보강할 경계값·예외 테스트를 '기능 이름 + 입력 조건(빈 값, 최소·최대값, 권한 거부, 네트워크 끊김 등)'으로 2~3개 제안하십시오. 경계값은 묶음 건수가 아니라 기능에 넣는 입력값의 경계를 뜻합니다.",
            "5. 즉시 조치: [확정 사실]의 즉시 조치 대상을 담당 행동(무엇을 채우거나 고칠지)과 함께 한 번만 쓰십시오. 같은 내용을 두 줄로 반복하지 마십시오.",
            ("6. 근본 대책: " + ", ".join(measure) + " 유형만 '유형 → 재발 방지책' 형식으로 유형마다 서로 다른 대책 한 가지씩 쓰십시오. 유형마다 [근본 대책 참고 방향]의 해당 줄을 따르고, 여러 유형에 같은 문장을 쓰지 마십시오."
             + (f" {', '.join(zero)}은(는) 0건이므로 쓰지 마십시오." if zero else ""))
            if measure else "6. 근본 대책: 문제 유형이 0건이므로 '현행 작성 품질 유지'라고 한 줄만 쓰십시오.",
            "7. 마크다운 표(|), <br> 태그, 5번 이후 목차를 쓰지 마십시오. 건수는 '48건 (76.2%)'처럼 쓰십시오.",
            "8. 이 작성 지침 문장을 출력에 옮겨 쓰지 마십시오. 각 굵은 항목명 뒤에는 이 데이터에 대한 분석 내용만 1~3문장으로 쓰십시오.",
        ]
        # [핵심 숫자] 줄의 '분류 분포 표'·'근본 대책 대상 유형'은 제어용 정보라 본문에 베끼지 않도록 프롬프트에서는 제거
        summary_for_prompt = re.sub(r" / (?:분류 분포 표|근본 대책 대상 유형): [^/\n]*", "", data_summary)
        guide_text = "\n".join(guide_lines)
        _hints = measure_hints(facts)
        hint_text = "\n".join(f"- {k} → {_hints[k]}" for k in measure) or "- (대상 유형 없음)"
        prompt = f"""당신은 수석 QA 및 검증 데이터 분석 전문가입니다.
리포트의 1번(현황)과 2번(분포)은 시스템이 이미 정확한 숫자로 작성했습니다. 당신은 3번과 4번 섹션만 작성하십시오.

[참고 집계표 (근거 확인용)]
{summary_for_prompt}

[1차 분석 인사이트]
{analysis_result}

[사용자 질문]
{question}

{_threshold_rules(defect_threshold)}

[확정 사실 — 숫자는 여기 있는 것만 사용]
{facts["issue_brief"]}

[작성 지침 — 출력에 옮겨 쓰지 말 것]
{guide_text}

[근본 대책 참고 방향 — 유형마다 이 방향을 이 데이터에 맞게 다듬어 쓰십시오]
{hint_text}

[출력 형식 — 아래 제목과 굵은 항목명 그대로, 그 뒤에 내용만 작성]
### 3. 데이터 품질 리스크 및 취약 구간 진단 (사내 기준 {defect_threshold}% 관점)
- **미기입·오기 의심 점검**:
- **TC 내용 품질 점검**:
- **검증 편중 및 예외 테스트 보완 관점**:

### 4. 실무 조치 제안 (시점별 로드맵 및 R&R)
- **즉시 조치 (24시간 내 / QA·검증 엔지니어)**:
- **근본 대책 (1개월 내 / 개발·품질관리 파트)**:
"""
    elif is_tc:
        color_instruction = (
            "- [셀 배경색 위치 및 문맥별 실제 의미 분석] 표의 내용을 바탕으로 색상이 강조된 이유를 설명하십시오."
            if has_color_cells
            else "- 본 엑셀 파일에는 셀 배경색(빨강/노랑 등)이 칠해진 셀이 단 1건도 없으므로, 절대 '빨강 배경', '노랑 배경', '주의 표시(🔴)'라는 단어를 언급하지 마십시오."
        )

        prompt = f"""당신은 수석 QA 및 검증 데이터 분석 전문가입니다.
반드시 아래 [파이썬 정밀 집계 및 데이터 요약]에 적힌 **실제 컬럼명과 실제 계산된 건수·비중(%)**만 그대로 사용하여 고품질 분석 리포트를 작성하십시오.

[절대 준수 규칙 — 위반 시 심각한 오류]
1. **[환각 절대 금지]** [파이썬 정밀 집계 및 데이터 요약]에 없는 분류 이름이나 없는 숫자를 절대 스스로 지어내지 마십시오.
2. **[원본 샘플 행 나열 절대 금지]** 절대 `5.`, `6.` 같은 추가 목차를 만들거나 `[대표 행 참고 샘플]`의 개별 TC 행(TC-001, TC-002 등)을 줄줄이 복사·나열하지 마십시오. 오직 아래 **1번~4번 필수 목차까지만 작성하고 즉시 종료**하십시오.
3. 마크다운 표(|)나 HTML 줄바꿈 태그(<br>)를 절대 사용하지 말고, 불릿 리스트(- )로만 깔끔하게 작성하십시오.
4. 건수와 비중(%)을 표기할 때는 반드시 '48건 (76.2%)'처럼 단위와 공백을 띄어 쓰십시오.
5. {color_instruction}
6. 현재 사용자가 설정한 사내 관리 기준값은 **{defect_threshold}%**입니다. 아래 [기준값 해석 규칙]에 따라 문제 비율이 기준을 넘은 항목(🚨)과 비중이 큰 중점 관리 구간(🎯)을 구분해 깊이 있게 설명하십시오.

{_threshold_rules(defect_threshold)}

[파이썬 정밀 집계 및 데이터 요약]
{data_summary}

[1차 분석 인사이트]
{analysis_result}

[사용자 질문]
{question}

[필수 출력 목차 (반드시 아래 1~4번만 작성하고 5번 이후는 절대 만들지 마십시오)]
### 1. 전체 데이터 현황 (사내 기준 {defect_threshold}%)
- 전체 조회 건수, 실제 존재하는 주요 컬럼 구성, 사내 기준({defect_threshold}%) 대비 미기입(공란)·오기 의심 또는 판정 상태 핵심 요약 (N/A는 결함 아님)

### 2. 항목별 분포와 비슷한 TC 묶음
- **실제 분류 컬럼별 분포**: '[컬럼명] 항목별 분포 집계' 표가 있는 분류 열(예: Category, Priority, Test Technique, Domain, Sub System 등)의 항목별 건수 (비중%) 및 사내 기준({defect_threshold}%) 이상 집중 항목 정리. [핵심 숫자]의 '분류 분포 표'에 컬럼이 나와 있으면 그 표의 분포를 반드시 쓰고, '없음'일 때만 '분류 컬럼 없음'이라고 한 줄만 쓰고, TC ID·Title·Procedure 같은 컬럼의 작성 건수를 분포처럼 나열하지 마십시오.
- **시나리오 키워드 그룹핑 분포**: [유사 시나리오·키워드 그룹핑 집계] 표에 나온 상위 시나리오 묶음별 건수 (비중%)와 대표 사례 1~2건만 짧게 인용

### 3. 데이터 품질 리스크 및 취약 구간 진단 (사내 기준 {defect_threshold}% 관점)
- **미기입(공란)·오기 의심 및 미실행(Not Run) 점검**: [전체 컬럼별 데이터 작성 현황] 표에서 미기입·오기 의심 비율이 사내 기준({defect_threshold}%)을 초과한 컬럼의 구체적 건수·비중 지적 (N/A는 결함 아님). 기준을 넘은 컬럼이 없어도 '없음' 한 단어로 끝내지 말고, 미기입·오기 의심이 많은 상위 컬럼 2~3개를 'Description 미기입 50건 (79.4%, 기준 이내)'처럼 컬럼명과 건수를 함께 쓰십시오(컬럼명 없이 건수만 쓰지 마십시오). 모두 0건이면 '미기입·오기 의심 0건'이라고 쓰십시오.
- **TC 내용 품질 점검**: [TC 품질 점검①] 표의 '절차는 있는데 기대결과가 빈 TC' 건수와 대표 ID, [TC 품질 점검②] 표의 중복 의심 묶음 수와 대표 ID를 언급하십시오. 중복은 확정하지 말고 '중복 의심(검토 필요)'으로 표현하십시오. 두 표가 없거나 0건이면 '해당 없음'으로 한 줄만 쓰십시오.
- **검증 편중 및 예외 테스트 보완 관점**: 시나리오 그룹핑·분포 표에서 비중이 큰 묶음과 적은 묶음을 근거로 편중 여부와 경계값·예외 처리 테스트 보강 필요성을 쓰십시오. '없음' 한 단어로 끝내지 마십시오.

### 4. 실무 조치 제안 (시점별 로드맵 및 R&R)
(아래 두 줄을 반드시 모두 작성하십시오. 괄호 안 설명을 그대로 베끼지 말고, 이 데이터의 실제 컬럼명·TC ID·건수를 넣어 구체적으로 쓰십시오.)
- **즉시 조치 (24시간 내 / QA·검증 엔지니어)**: (기대결과 누락 TC, 미기입·오기 의심이 많은 컬럼, 중복 의심 TC 등 바로 고칠 대상을 ID·건수와 함께)
- **근본 대책 (1개월 내 / 개발·품질관리 파트)**: ([핵심 숫자]의 '근본 대책 대상 유형'에 있는 유형만, 유형마다 서로 다른 재발 방지책을 '유형 → 대책' 형식으로 한 가지씩. 거기 없는 유형(0건)은 쓰지 마십시오. 같은 문장을 반복하지 마십시오.)
"""
    else:
        prompt = f"""당신은 사내 데이터 분석 전문 AI 에이전트입니다.
아래 [파이썬 정밀 집계 및 데이터 요약](적용된 사내 품질 기준값: {defect_threshold}%)의 실제 수치만 사용하여 상세 분석 리포트를 작성하십시오.
집계표에 없는 숫자를 절대 지어내지 마시고, 원본 샘플 행을 나열하지 마십시오. 반드시 아래 1~4번 목차만 불릿(-) 리스트로 작성하고 종료하십시오.

{_threshold_rules(defect_threshold)}

[파이썬 정밀 집계 및 데이터 요약]
{data_summary}

[1차 분석 인사이트]
{analysis_result}

[사용자 질문]
{question}

[필수 출력 목차]
### 1. 핵심 추세 요약 (사내 기준 {defect_threshold}%)
### 2. 주요 항목별 분포 및 기준({defect_threshold}%) 초과 구간 분석 (건수 및 비중% 명시)
### 3. 데이터 기반 원인 가설 (다각도 관점 추론)
### 4. 실무 조치 제안 (즉시 조치 24h / 근본 대책 1개월 R&R 및 기대 효과)
"""

    # 숫자 검증(verifier) 단계에서 오류가 나와 다시 쓰는 경우: 무엇이 틀렸는지 프롬프트 끝에 알려 줌
    verify_feedback = str(state.get("verify_feedback", "") or "").strip()
    if verify_feedback:
        prompt += f"""
[이전 답변의 숫자 오류 — 이번 답변에서는 반드시 고쳐 쓰십시오]
{verify_feedback}
- 위 숫자는 [확정 사실]·집계표의 값으로 바꾸고, 집계표에 없는 숫자는 쓰지 마십시오.
"""

    configurable = (config or {}).get("configurable", {}) or {}
    raw_report, elapsed = call_llm(
        prompt,
        mode=mode,
        api_keys=configurable.get("api_keys"),
        local_model=configurable.get("local_model"),
    )

    # 실행 흐름도용 기록 (몇 번째 작성인지, AI 호출 시간, 1·2번을 코드가 썼는지)
    trace = list(state.get("run_trace") or [])
    attempt = 1 + sum(1 for t in trace if t.get("node") == "reporter")
    step = {"node": "reporter", "sec": round(float(elapsed), 2), "attempt": attempt,
            "fixed_sections": use_fixed, "prompt_chars": len(prompt), "ok": not is_llm_failure(raw_report)}

    if is_llm_failure(raw_report) and verify_feedback and state.get("report"):
        # 재작성 호출만 실패한 경우: 처음 리포트를 살리고 verifier가 보정·경고하도록 넘김
        return {"elapsed_time": round(prev_elapsed + elapsed, 2), "verify_retry_failed": True,
                "run_trace": trace + [step]}
    if is_llm_failure(raw_report):
        # 실패 안내문을 리포트 정제/보완 로직에 태우지 않고 그대로 실패로 반환
        return {
            "report": raw_report,
            "llm_error": raw_report,
            "elapsed_time": round(prev_elapsed + elapsed, 2),
            "run_trace": trace + [step],
        }
    if use_fixed:
        # 모델이 1·2번을 다시 썼으면 버리고 3번부터 사용, 코드가 쓴 1·2번을 앞에 붙임
        m3 = re.search(r"^#*\s*3\.", raw_report, flags=re.MULTILINE)
        body = raw_report[m3.start():] if m3 else raw_report
        body = _strip_prompt_echo(body, guide_lines)
        body = _drop_zero_type_measures(body, data_summary, allowed_types=facts.get("measure_types") or [])
        body = _fix_repeated_section4(body, facts)
        body = _fix_bias_section(body, facts)
        raw_report = facts["fixed_sections"].rstrip() + "\n\n" + body.lstrip()
    elif is_tc:
        raw_report = _drop_zero_type_measures(raw_report, data_summary)
    final_report = _ensure_complete_report(
        raw_report, verdict_banner=verdict_banner, is_tc=is_tc, has_color_cells=has_color_cells
    )

    return {
        "report": final_report,
        "elapsed_time": round(prev_elapsed + elapsed, 2),
        "run_trace": trace + [step],
    }
