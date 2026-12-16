# data_agent/state.py
from typing import TypedDict, Any

class AgentState(TypedDict, total=False):
    question: str                   # 사용자 또는 AI 비서 생성 질문
    mode: str                       # 실행 모델 모드 (cloud_groq, cloud_gemini, local_ollama, mock)
    data_summary: str               # 파이썬이 선계산한 정밀 기초통계 및 데이터 요약
    defect_threshold: float         # 사내 품질 기준값 (기본 1.5%)
    analysis_result: dict[str, Any] # 1단계 Analyzer 노드 분석 결과
    report: str                     # 2단계 Reporter 노드 최종 마크다운 리포트
    elapsed_time: float             # 총 소요 시간(초)
    llm_error: str                  # LLM 호출 실패 시 실패 안내문 (정상이면 키 없음)
    report_facts: dict[str, Any]    # TC 리포트 1·2번 섹션(코드 작성)과 3·4번용 확정 사실 (data_agent.report_facts)
    verification: dict[str, Any]    # 3단계 Verifier 노드 숫자 검증 결과 {status, checked, errors, corrected, retried}
    verify_feedback: str            # 숫자 오류 내용 (있으면 reporter가 1회 재작성, 끝나면 빈 문자열)
    verify_retry: int               # 재작성 요청 횟수 (최대 1회)
    verify_retry_failed: bool       # 재작성 중 LLM 호출이 실패해 이전 리포트를 유지했는지
    run_trace: list[dict[str, Any]] # 노드별 실행 기록 [{node, sec, ...}] -> 화면 '실행 흐름도'에 표시
    # ※ API 키·로컬 모델명은 state에 넣지 않음(결과/히스토리 JSON에 저장되는 것 방지).
    #   invoke(..., config={"configurable": {"api_keys": ..., "local_model": ...}})로 전달


