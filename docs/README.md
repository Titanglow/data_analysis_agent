# 자연어 기반 사내 데이터·문서 통합 분석 AI Agent (data_analysis_agent)

엑셀/CSV/워드/텍스트 데이터를 올려 사내 기준(%)에 맞춰 다차원 분석하고, RAG(사내 지식)를 융합하여 3대 AI 비교 보고서(Word/Excel) 및 대화형 채팅 내역(.txt) 추출까지 완수하는 실무형 AI 에이전트입니다.

## 🔄 1. 한눈에 보는 파이썬(`.py`) 파일 간 실행 흐름도 (최종 아키텍처)

```mermaid
flowchart TB
    User(["👤 사용자 (웹 브라우저)"])

    subgraph "Streamlit UI (app.py)"
        Upload["📂 파일 업로드
(Excel, CSV, Word)"]
        Sample["💡 1초 체험 샘플 로더
(sample_file 폴더)"]
        Chat["💬 팝업 채팅방 / RAG 지식"]
        Bookmark["📜 분석 이력 북마크 복원
⚙️ 관리자 대량 삭제 모드"]
    end

    subgraph "데이터 로드 & 분리 (data_loader.py)"
        RealDB[("🗄️ 실무 DB
internal_analysis.db")]
        SampleDB[("🗄️ 샘플 DB
sample_analysis.db")]
    end

    subgraph "분석 엔진 (graph.py & llm.py)"
        Analyzer["📊 analyzer_node
(통계/사내 기준 초과 추출)"]
        Reporter["📝 reporter_node
(무환각 4단락 리포트)"]
        LLM["🤖 멀티 LLM 병렬 추론
(Ollama, Groq, Gemini)"]
    end

    subgraph "결과 출력 (excel_exporter.py)"
        MasterExcel["📥 마스터 엑셀 (.xlsx)
(비교표 + 집계 + 원본)"]
        MasterWord["📄 마스터 워드 (.docx)
(통합 요약 + 모델별 리포트)"]
        HistoryJSON["💾 JSON 이력 저장
(history_real / history_sample)"]
    end

    User --> Upload & Sample & Bookmark
    Upload --> |업로드| RealDB
    Sample --> |가상 파일 로드| SampleDB
    
    RealDB & SampleDB --> |자연어 SQL 집계| Analyzer
    Chat --> |RAG 사내 지식| Reporter
    
    Analyzer --> Reporter
    Reporter --> LLM
    
    LLM --> MasterExcel & MasterWord & HistoryJSON
    HistoryJSON --> |1초 화면 복원| Bookmark
```

## 🚀 2. 주요 기능
- 엑셀 양식 자동 검증 및 사내 기준값(%) 연동
- RAG 사내 지식 문서(Word/TXT/HWP) 주입 파이프라인
- 3대 멀티 LLM(로컬 Ollama, Groq, Gemini) 동시 병렬 분석 비교
- 대화형 후속 질문 채팅방 (팝업 모드 및 대화 기록 내보내기 지원)
- **분석 이력(History) 폴더 북마크 자동 저장 및 1초 복원**
- **관리자 전용(비밀번호: 2015) 북마크 대량 삭제 및 로그 CSV 내보내기**

## 📁 3. 프로젝트 주요 폴더 및 파일
- `app.py`: Streamlit 메인 UI (파이프라인 통제, RAG, 팝업 채팅, 히스토리 관리)
- `internal_analysis.db` / `sample_analysis.db` (실무/샘플 데이터 완전 분리)
- `history_real.json` / `history_sample.json` (실무/샘플 분석 기록 영구 분리 보존)
- `sample_file/`: 실무진 시연 및 1초 체험을 위한 샘플 엑셀/워드 문서 보관 폴더
- `docs/`: 주간 보고서 및 상세 기획 문서 보관
