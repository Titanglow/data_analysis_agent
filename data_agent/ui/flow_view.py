# data_agent/ui/flow_view.py
"""
'🧭 에이전트 실행 흐름도' 화면 (2026-12-16 추가).

Dify 캔버스처럼 노드 박스를 선으로 이어, 분석 1건이 실제로 어떤 순서로 처리됐는지 보여 준다.
- 노드 색: 파랑 = 코드(파이썬), 보라 = AI 호출, 하늘 = 입력, 초록 = 출력
- 박스 안에는 이번 분석의 실제 기록(건수, 소요 시간, 재작성 여부, 숫자 대조 수)을 채운다.
  기록 출처: 그래프 노드가 남긴 state['run_trace'] + 분석 실행 전 단계 정보(res['flow_pre'])
- verifier → reporter 주황 점선은 실제로 재작성이 일어났을 때만 켜진다.
- 외부 라이브러리·스크립트 없이 HTML/CSS만 사용 (사내망 서버에서도 그대로 동작)
"""
from __future__ import annotations

from html import escape

from data_agent.nodes.verifier_node import verification_short

_CSS = """
<style>
.af-wrap{background:#F2F4F7;background-image:radial-gradient(rgba(133,133,173,.28) 1px,transparent 1px);
  background-size:16px 16px;border-radius:14px;padding:14px 14px 10px;overflow-x:auto;
  font-family:-apple-system,"Malgun Gothic","맑은 고딕","Noto Sans KR",sans-serif}
.af-grid{display:grid;grid-template-columns:minmax(150px,1fr) 26px minmax(150px,1fr) 26px minmax(150px,1fr) 26px minmax(150px,1fr) 26px minmax(170px,1.1fr);
  align-items:stretch;min-width:900px}
.af-n{background:#fff;border:1.5px solid #EAECF0;border-radius:13px;box-shadow:0 4px 8px -2px rgba(16,24,40,.10);padding:9px 11px;color:#101828}
.af-n.done{border-color:#17B26A}.af-n.retry{border-color:#F79009}.af-n.fail{border-color:#F04438}.af-n.off{opacity:.55;border-style:dashed}
.af-h{display:flex;align-items:center;gap:7px;font-weight:700;font-size:13.5px;color:#101828}
.af-ic{width:23px;height:23px;border-radius:7px;display:flex;align-items:center;justify-content:center;font-size:12px;color:#fff;flex:none}
.af-code{background:#296DFF}.af-llm{background:#7A5AF8}.af-io{background:#0BA5EC}.af-out{background:#17B26A}
.af-f{font-size:10.5px;color:#676F83;margin-top:2px;word-break:break-all}
.af-d{margin-top:6px;font-size:11.5px;color:#354052;background:#F9FAFB;border-radius:8px;padding:5px 7px;line-height:1.5}
.af-b{display:inline-block;font-size:10.5px;padding:1px 7px;border-radius:9px;margin-top:6px;font-weight:600}
.af-ok{background:#ECFDF3;color:#067647}.af-wa{background:#FFFAEB;color:#B54708}.af-er{background:#FEF3F2;color:#B42318}.af-gr{background:#F2F4F7;color:#475467}
.af-ar{display:flex;align-items:center;justify-content:center;color:#98A2B2;font-size:16px}
.af-v{display:flex;justify-content:center;gap:14px;font-size:11px;color:#98A2B2;height:34px;align-items:center}
.af-v b{font-size:17px;font-weight:400}.af-v .af-loop{color:#F79009;font-weight:600}
.af-lg{margin-top:9px;font-size:11px;color:#676F83}
.af-lg i{display:inline-block;width:10px;height:10px;border-radius:3px;margin:0 4px 0 10px;vertical-align:-1px}
.af-t{font-weight:700;font-size:14px;color:#101828}.af-s{font-size:11.5px;color:#676F83;margin:1px 0 10px}
</style>
"""


def _node(icon: str, kind: str, title: str, file: str, detail: str, badge: str, badge_cls: str, state: str) -> str:
    return (
        f'<div class="af-n {state}"><div class="af-h"><div class="af-ic af-{kind}">{icon}</div>{escape(title)}</div>'
        f'<div class="af-f">{escape(file)}</div><div class="af-d">{detail}</div>'
        f'<span class="af-b af-{badge_cls}">{escape(badge)}</span></div>'
    )


def _sec(x) -> str:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return "-"
    if v < 0.01:
        return "0.01초 미만"
    return f"{v:.2f}초" if v < 1 else f"{v:.1f}초"


def build_flow_html(res: dict, model_label: str = "") -> str:
    """분석 결과 1건(res) → 실행 흐름도 HTML"""
    trace = list(res.get("run_trace") or [])
    pre = res.get("flow_pre") or {}
    has_trace = bool(trace)
    rep = [t for t in trace if t.get("node") == "reporter"]
    ver = [t for t in trace if t.get("node") == "verifier"]
    ana = next((t for t in trace if t.get("node") == "analyzer"), {})
    v_final = res.get("verification") or {}
    retried = len(rep) > 1
    is_mock = res.get("mode") == "mock" or "mock" in str(model_label).lower()

    # ① 시작 · 파일 읽기
    rows = pre.get("rows")
    d1 = escape(str(pre.get("file") or "데이터")[:40]) + (f"<br>{rows:,}건 조회" if isinstance(rows, int) else "")
    if pre.get("rag"):
        d1 += " · 사내 규정 참고"
    n1 = _node("📂", "io", "시작 · 데이터 읽기", "tools/data_loader.py", d1, "완료", "ok", "done")

    # ② 집계 · 기준 판정
    vf = ((res.get("report_facts") or {}).get("verify") or {})
    d2 = []
    if vf:
        d2.append(f"미기입 {vf.get('blank_total', 0)}칸 · 오기 의심 {vf.get('suspect_total', 0)}칸")
    if pre.get("verdict"):
        d2.append(escape(pre["verdict"]))
    if pre.get("threshold") is not None:
        d2.append(f"사내 기준 {pre['threshold']}%")
    n2 = _node("∑", "code", "집계 · 기준 판정", "excel_exporter.py", "<br>".join(d2) or "결과 상태·컬럼별 작성현황 집계",
               f"코드 · {_sec(pre.get('stat_sec'))}" if pre.get("stat_sec") is not None else "코드", "ok", "done")

    # ③ 확정 사실 · 1·2번 (TC 데이터만)
    fixed = any(t.get("fixed_sections") for t in rep) if rep else bool((res.get("report_facts") or {}).get("fixed_sections"))
    if not has_trace:
        n3 = _node("{ }", "code", "확정 사실 · 1·2번", "report_facts.py", "기록 없음 (예전 분석)", "-", "gr", "")
    elif fixed:
        ncol = len(vf.get("columns") or {})
        n3 = _node("{ }", "code", "확정 사실 · 1·2번", "report_facts.py",
                   f"1·2번 섹션 코드 작성<br>숫자 정답표 ({ncol}개 컬럼)",
                   f"코드 · {_sec(pre.get('facts_sec'))}" if pre.get("facts_sec") is not None else "코드", "ok", "done")
    else:
        n3 = _node("{ }", "code", "확정 사실 · 1·2번", "report_facts.py",
                   "TC 데이터가 아니라 건너뜀<br>(1~4번 모두 AI 작성)", "건너뜀", "gr", "off")

    # ④ analyzer
    d4 = "핵심 수치·이상 징후 추출<br>(AI 호출 없음)"
    if ana:
        d4 = f"이상 징후 {ana.get('anomalies', 0)}개 · 분포 {ana.get('trends', 0)}개 추출<br>(AI 호출 없음)"
    n4 = _node("🔎", "code", "analyzer", "nodes/analyzer_node.py", d4,
               f"코드 · {_sec(ana.get('sec'))}" if ana else "코드", "ok", "done" if has_trace else "")

    # ⑤ reporter (AI)
    if rep:
        parts = [f"{'1차' if i == 0 else '재작성'} {_sec(t.get('sec'))}" + ("" if t.get("ok", True) else " (실패)") for i, t in enumerate(rep)]
        what = "3·4번 진단·조치 작성" if fixed else "1~4번 리포트 작성"
        d5 = f"{what}<br>{' + '.join(parts)}"
        failed = not rep[-1].get("ok", True) and not res.get("report")
        b5 = ("테스트 모드" if is_mock else "AI") + f" · {len(rep)}회 실행"
        st5 = "fail" if failed else ("retry" if retried else "done")
        cls5 = "er" if failed else ("wa" if retried else "ok")
    else:
        d5, b5, st5, cls5 = "기록 없음 (예전 분석)", "AI", "", "gr"
    if model_label:
        d5 = escape(str(model_label)) + "<br>" + d5
    n5 = _node("✦", "llm", "reporter (AI)", "nodes/reporter_node.py → llm.py", d5, b5, cls5, st5)

    # ⑥ verifier
    if ver:
        lines = []
        for i, t in enumerate(ver):
            label = "1차" if i == 0 else "2차"
            s = t.get("status")
            if s == "retrying":
                lines.append(f"{label}: 틀린 숫자 {t.get('errors', 0)}개 → 재작성 요청")
            elif s in ("pass", "retry_pass"):
                lines.append(f"{label}: {t.get('checked', 0)}개 대조 모두 일치")
            elif s == "corrected":
                lines.append(f"{label}: {t.get('corrected', 0)}개 자동 보정")
            elif s == "warn":
                lines.append(f"{label}: {t.get('errors', 0)}개 불일치 → 경고")
            elif s == "skipped":
                lines.append(f"{label}: AI 실패로 검증 생략")
        short = verification_short(v_final)
        st6 = "retry" if v_final.get("status") in ("warn",) else "done"
        cls6 = "wa" if v_final.get("status") in ("warn", "corrected") else ("gr" if short == "-" else "ok")
        n6 = _node("✓", "code", "verifier · 숫자 검증", "nodes/verifier_node.py", "<br>".join(lines) or "-",
                   short if short != "-" else "생략", cls6, st6)
    else:
        n6 = _node("✓", "code", "verifier · 숫자 검증", "nodes/verifier_node.py", "기록 없음 (예전 분석)", "-", "gr", "")

    # ⑦ 결과 · 파일, ⑧ 종료
    note = " · 검증 문구 포함" if v_final.get("status") in ("warn", "corrected") else ""
    n7 = _node("⬇", "out", "결과 · 파일", "summary.py · excel_exporter.py", f"한눈에 보기 · 엑셀 · 워드{note}", "완료", "ok", "done")
    n8 = _node("■", "out", "종료 · 결과 보관", "ui/chatflow.py",
               f"총 {_sec(res.get('elapsed_time'))}<br>{escape(str(res.get('analyzed_at', '-')))}", "완료", "ok", "done")

    loop = ('<span class="af-loop"><b>⇡</b> 틀린 숫자 → 1회 재작성</span>' if retried
            else '<span><b>⇡</b> 틀리면 1회 재작성</span>')
    grid = (
        f'<div class="af-grid">{n1}<div class="af-ar">➜</div>{n2}<div class="af-ar">➜</div>{n3}'
        f'<div class="af-ar">➜</div>{n4}<div class="af-ar">➜</div>{n5}</div>'
        f'<div class="af-grid">{"<div></div>" * 8}<div class="af-v"><span><b>⇣</b> 검증</span>{loop}</div></div>'
        f'<div class="af-grid"><div></div><div></div><div></div><div></div>{n8}<div class="af-ar">⬅</div>{n7}'
        f'<div class="af-ar">⬅</div>{n6}</div>'
    )
    sub = "이번 분석이 실제로 지나간 길입니다. 초록 = 실행 완료, 주황 = 다시 실행, 점선 = 건너뜀"
    if not has_trace:
        sub = "이 결과는 실행 기록을 남기기 전에 분석한 것이라 구조만 보여 줍니다. 다시 분석하면 실제 기록이 채워집니다."
    legend = ('<div class="af-lg"><i style="background:#0BA5EC"></i>입력<i style="background:#296DFF"></i>코드(파이썬)'
              '<i style="background:#7A5AF8"></i>AI 호출<i style="background:#17B26A"></i>출력</div>')
    if not has_trace:  # 예전 기록: 실제로 어떻게 돌았는지 모르므로 완료 표시(초록 테두리)를 하지 않음
        grid = grid.replace('class="af-n done"', 'class="af-n"')
    return (f'{_CSS}<div class="af-wrap"><div class="af-t">🧭 에이전트 실행 흐름도</div>'
            f'<div class="af-s">{sub}</div>{grid}{legend}</div>')
