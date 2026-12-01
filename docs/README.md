# 📊 자연어 기반 사내 데이터·문서 통합 분석 AI Agent (`data_analysis_agent`)

엑셀/CSV/워드/텍스트 데이터를 올려 사내 기준(%)에 맞춰 다차원 분석하고, RAG(사내 지식)를 융합하여 3대 AI 비교 보고서(Word/Excel) 및 대화형 채팅 내역(.txt) 추출까지 완수하는 실무형 AI 에이전트입니다.

## 🚀 주요 기능
- 엑셀 양식 자동 검증 및 사내 기준값(%) 연동
- RAG 사내 지식 문서(Word/TXT/HWP) 주입 파이프라인
- 3대 멀티 LLM(로컬 Ollama, Groq, Gemini) 동시 병렬 분석 비교
- 대화형 후속 질문 채팅방 (팝업 모드 및 대화 기록 내보내기 지원)
- 분석 이력(History) 폴더 북마크 드롭다운 1초 복원
- ⚙관리자 다이얼로그 전용 북마크 대량 삭제 및 로그 CSV 백업 (비번: )

## 📁 주요 아키텍처
- `app.py`: Streamlit 메인 UI 
- `internal_analysis.db` / `sample_analysis.db` (실무/샘플 데이터베이스 철통 분리)
- `history_real.json` / `history_sample.json` (실무/샘플 분석 기록 영구 분리 보존)

---

## 🔄 1. 한눈에 보는 파이썬(`.py`) 파일 간 실행 흐름도 (최종 아키텍처)

```mermaid
flowchart TB
    User(["👤 사용자 (웹 브라우저)"])

    subgraph UI["🖥️ 1. 메인 대시보드 & 워크플로우 계층 (app.py)"]
        Upload["📂 다중 파일 업로드 & 확장자별 분류<br/>(📊Excel / 📈CSV / 📄Word / 📝TXT)"]
        NL2SQL["🤖 build_smart_sql() & _detect_mentioned_columns()<br/>(전체조회 · 컬럼별 핀셋 추출 · 부분키워드)"]
        ExtHub["🌟 4️⃣ 플로팅 팝업 채팅방(A) & 3회 검증(C)<br/>💬 1·2·3번 자유 스크롤 · 데이터 다이어트 기반 팝업 채팅"]
    end

    subgraph ConfigState["⚙️ 2. 설정 & 상태 스키마 계층"]
        Cfg["📌 data_agent/config.py<br/>(에메랄드 테마 #059669 · 사내 기본 기준 1.5%)"]
        St["🗂️ data_agent/state.py<br/>(LangGraph AgentState 스키마)"]
    end

    subgraph Loader["🗄️ 3. 데이터·문서 파싱 및 DB 계층 (data_agent/tools/data_loader.py)"]
        Parse["📄 다중 포맷 & 배경색 파서<br/>(메인/보조 분리 · 실제 RGB 감지 · 워드 파싱)"]
        SQLite[("💾 internal_analysis.db<br/>(SQLite 실시간 동기화)")]
    end

    subgraph Vis["📊 4. 양식 검증 & 다차원 시각화 계층 (data_agent/tools/visualizer.py)"]
        ValBanner["🛡️ render_validation_banner()<br/>(작성률% · 단일값 배제 · 중복ID)"]
        Charts["📈 render_smart_charts()<br/>(4대 KPI · 가로 TOP 순위 · 유사 시나리오)"]
    end

    subgraph Graph["🧠 5. LangGraph 분석 엔진 (data_agent/graph.py)"]
        Start(("START"))
        Analyzer["⚙️ nodes/analyzer_node.py<br/>[1단계: 파이썬 전수 집계]<br/>미기입 TC ID 명단·기준 초과(%) 100% 산출"]
        Reporter["📝 nodes/reporter_node.py<br/>[2단계: 무환각 리포트 생성]<br/>🚨/✅ 판정 배너 + 샘플 덤프 차단"]
        EndNode(("END"))
    end

    subgraph LLMs["⚡ 6. 멀티 LLM 라우터 (data_agent/llm.py)"]
        Ollama["🔒 Local: Ollama<br/>(사내보안)"]
        Groq["⚡ Cloud: Groq<br/>(토큰 한도 초과 방지 최적화)"]
        Gemini["☁️ Cloud: Gemini<br/>(Google API)"]
    end

    subgraph Exporter["📥 7. 다중 포맷 패키징 계층 (data_agent/excel_exporter.py)"]
        StatTables["📋 build_korean_stat_tables()<br/>(미기입 ID 전수 명단 · 통계표)"]
        OutFiles["📚 마스터 엑셀(.xlsx) & 📄 워드(.docx)<br/>(워드 2p~ AI별 강제 쪽나누기)"]
    end

    User --> Upload
    Cfg -.-> UI & Vis
    St -.-> Graph
    Upload --> Parse
    Parse --> SQLite
    SQLite --> ValBanner & NL2SQL
    NL2SQL --> Charts
    Charts --> StatTables
    StatTables --> Start & ExtHub
    Start --> Analyzer
    Analyzer --> Reporter
    Reporter --> Ollama & Groq & Gemini
    Ollama & Groq & Gemini --> EndNode
    EndNode --> OutFiles
    ExtHub --> Ollama & Groq
    OutFiles --> User