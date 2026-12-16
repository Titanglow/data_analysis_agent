# 자연어 기반 사내 데이터·문서 통합 분석 AI Agent (data_analysis_agent)

엑셀/CSV/워드/텍스트 데이터를 올려 사내 기준(%)에 맞춰 다차원 분석하고, RAG(사내 지식)를 융합하여 멀티 AI 비교 보고서(Word/Excel) 및 대화형 채팅 내역(.txt) 추출까지 수행하는 실무형 AI 에이전트입니다.
사내 공용 서버(Linux)에서는 보안을 위해 **로컬 Ollama만** 사용하며, Groq·Gemini는 PoC 비교가 필요할 때만 사용자가 직접 API 키를 입력해 쓰는 선택 옵션입니다.

## 🔄 1. 한눈에 보는 파이썬(`.py`) 파일 간 실행 흐름도 (W51 최신)

```mermaid
flowchart TB
    User(["👤 사용자 (웹 브라우저, 여러 명 동시 접속)"])

    subgraph "Streamlit UI (app.py + ui/)"
        Upload["📂 파일 업로드
(Excel, CSV, Word, TXT)"]
        Sample["💡 1초 체험 샘플 로더
(sample_file 폴더)"]
        Chat["💬 팝업 채팅방 / RAG 지식"]
        Bookmark["📜 분석 이력 북마크 복원
⚙️ 관리자 대량 삭제 모드"]
    end

    subgraph "데이터 로드 (tools/data_loader.py)"
        Cache["⚡ 파싱 결과 세션 캐시
(같은 파일은 재파싱 안 함)"]
        SessionDB[("🗄️ 접속자별 세션 DB
.session_db/{internal|sample}_세션ID.db
(24시간 지나면 자동 정리)")]
    end

    subgraph "집계 (excel_exporter.py)"
        Stats["📊 결과 상태 집계(PASS/FAIL/미실행/N/A/미기입)
컬럼별 작성현황 · 사내 기준 판정"]
    end

    subgraph "분석 엔진 (graph.py → nodes/ → llm.py)"
        Analyzer["🔎 analyzer_node
(통계·키워드 스캔, LLM 없음)"]
        Reporter["📝 reporter_node
(1·2번 현황·분포는 코드 작성,
3·4번 진단·조치만 LLM 작성)"]
        Verifier["✅ verifier_node
(AI 리포트 숫자를 집계와 대조,
틀리면 1회 재작성 → 보정·경고)"]
        LLM["🤖 LLM 호출
🔒 Ollama(기본, 컨텍스트 자동 확장)
⚡ Groq / ☁️ Gemini (선택, 키 입력 시)"]
    end

    subgraph "결과 출력"
        MasterExcel["📥 마스터 엑셀 (.xlsx)
(비교표 + 집계 + 원본)"]
        MasterWord["📄 마스터 워드 (.docx)
(통합 요약 + 모델별 리포트)"]
        HistoryJSON["💾 JSON 이력 저장 (공용)
history_real / history_sample
(잠금 + 원자적 쓰기, 손상 시 백업)"]
    end

    User --> Upload & Sample & Bookmark
    Upload --> Cache
    Sample --> Cache
    Cache --> |접속자 본인 DB에만 기록| SessionDB
    SessionDB --> |"자연어 SQL (읽기 전용)"| Stats
    Stats --> Analyzer
    Chat --> |RAG 사내 지식| Reporter

    Analyzer --> Reporter
    Reporter --> LLM
    Reporter --> Verifier
    Verifier --> |"숫자 오류 시 1회"| Reporter

    Verifier --> |성공한 모델만| MasterExcel & MasterWord & HistoryJSON
    HistoryJSON --> |1초 화면 복원| Bookmark
```

> LLM 호출이 실패하면 가짜 리포트를 만들지 않고 **"분석 실패" 표시**와 원인(연결 오류, 모델 없음, 시간 초과 등)을 화면에 보여 줍니다. 모든 모델이 실패하면 이력에도 저장하지 않습니다.

## 🚀 2. 주요 기능
- 엑셀 양식 자동 검증 및 사내 기준값(%) 연동 (슬라이더 0.5 단위, 제조 데이터 기본 1.5% / 그 외 50%)
- TC 결과 판정: 결과(Result) 컬럼 값으로 PASS·FAIL·미실행·N/A·미기입을 구분 집계
  - 기준 문장 안의 "FAIL" 같은 단어는 FAIL로 세지 않음
  - **N/A는 의도적 기재(불필요·원복 등)로 보고 결함/미기입에서 제외**
  - **오기 의심:** 공란이 아니어도 `-`·`#` 같은 특수문자만, 또는 `a`·`e` 같은 한 글자만 적힌 칸은 TC 진행이 불가한 이슈(Jira task 대상)로 집계 (Priority `A`·Step `1`처럼 원래 1~2글자 코드를 쓰는 컬럼은 제외). 결과 칸의 O/X는 PASS/FAIL로 인식
  - 미실행(Not Run) 행의 실행결과 칸(Actual Result·Defect ID·Tester·Executed Date) 공란은 미기입과 따로 집계
  - 결과 컬럼이 없는 TC 절차서는 "FAIL 판정 불가"로 명시하고 미기입·항목 분포 위주로 분석
- **AI 리포트 구조:** 숫자를 옮기는 1번(현황)·2번(분류 분포·시나리오 묶음)은 코드가 정확히 작성하고, 해석이 필요한 3번(리스크 진단)·4번(즉시 조치·근본 대책)만 LLM이 확정 사실을 근거로 작성 (소형 모델의 숫자 오기·지시문 베끼기 방지)
- **AI 리포트 숫자 검증 (verifier):** AI가 쓴 3·4번의 숫자(컬럼별 미기입·오기 의심 건수와 비중, 전체 건수, 기대결과 누락, 중복 의심 묶음, '미기입 0건' 같은 단정)를 코드가 원본 집계와 한 번 더 대조
  - 틀리면 오류 내용을 알려 주고 **1회만** 다시 쓰게 하고, 그래도 남으면 아는 값은 자동 보정(🔧), 나머지는 리포트 끝 경고(⚠️)
  - 결과는 화면 배지(✅ 통과 / 🔁 재작성 후 통과 / 🔧 보정 / ⚠️ 불일치)와 엑셀·워드 '숫자 검증' 행, 3회 반복 비교표에 표시
- **한눈에 보기:** 화면 맨 위와 엑셀·워드 첫 장에 요약 > 주요 문제 > 개선할 부분 3칸 요약 (세부 통계·리포트 원문은 접어서 보기)
- 여러 시트를 합쳐 분석할 때 다른 시트에만 있는 칸은 미기입으로 세지 않음 (컬럼별 '대상 행 수' 표시)
- **TC 내용 품질 점검** (2번 화면 '🧪 TC 내용 품질 점검' 탭, 엑셀 핵심집계 시트·리포트에도 반영)
  - ① 절차는 있는데 기대결과(Expected Result / Pass/Fail Criteria) 칸이 비었거나 오기인 TC (별도 컬럼일 때만)
  - ② 중복 의심 TC: 내용 완전 동일 / 사전조건·입력·절차·기대결과 동일(제목만 다름) / bge-m3 의미 유사도로 표현만 바꾼 중복
  - ③ (버튼 실행) 로컬 LLM이 절차와 기대결과가 명확히 어긋나는 TC만 골라 이유 표시 → CSV 다운로드
- RAG 사내 지식 문서(Word/TXT/HWP) 주입 파이프라인
- 멀티 LLM(로컬 Ollama 기본 + 선택적 Groq, Gemini) 병렬 분석 비교
- 대화형 후속 질문 채팅방 (팝업 모드 및 대화 기록 내보내기 지원)
- 외부 뉴스(RSS) 참고 조회는 **기본 꺼짐** (켜면 질문 키워드가 외부로 전송되므로 사내 데이터 분석 시 주의)
- **분석 이력(History) 폴더 북마크 자동 저장(폴더 이름순 정렬) 및 1초 복원**
- **관리자 전용 북마크 대량 삭제 및 로그 CSV 내보내기** (비밀번호 기본 2015, `.env`의 `ADMIN_PASSWORD`로 변경 가능)

## 👥 3. 다중 사용자(서버) 운영 시 동작
- 접속자마다 DB·API 키·로컬 모델 선택이 **세션별로 분리**되어 서로의 분석에 영향을 주지 않습니다.
- 분석 이력(JSON)만 팀 공용으로 공유되며, 동시 저장 시에도 깨지지 않도록 잠금과 원자적 쓰기를 적용했습니다.
- SQL 편집기는 읽기 전용이라 DELETE/UPDATE 등은 실행되지 않습니다.

## ▶️ 4. 실행 방법
- 내 PC(Windows): `run.bat` 더블클릭
- 서버 PC(Linux): `bash run_server.sh` (tmux 세션 `agent`에서 실행, MobaXterm을 닫아도 유지)
  - 코드 업데이트 후: `git pull origin main` → `bash run_server.sh restart`
  - 로그 보기: `tmux attach -t agent` (빠져나오기: Ctrl+B 다음 D) / 종료: `bash run_server.sh stop`

## ⚙️ 5. 환경 변수 (.env, 모두 선택)
| 변수 | 기본값 | 설명 |
|---|---|---|
| `OLLAMA_BASE_URL` | `http://localhost:11434` | Ollama 서버 주소 |
| `LOCAL_MODEL_NAME` | `qwen2.5-coder:7b` | 기본 로컬 모델 (화면에서 세션별 변경 가능) |
| `OLLAMA_NUM_CTX_MAX` | `16384` | 프롬프트 길이에 맞춰 4k부터 자동 확장되는 컨텍스트 상한 |
| `OLLAMA_TIMEOUT_SEC` | `600` | 로컬 LLM 응답 대기 시간 |
| `LLM_CLOUD_TIMEOUT_SEC` | `90` | Groq/Gemini 응답 대기 시간 |
| `GROQ_API_KEY` / `GOOGLE_API_KEY`(또는 `GEMINI_API_KEY`) | 없음 | 클라우드 비교용 (사이드바 입력으로도 가능) |
| `ADMIN_PASSWORD` | `2015` | 관리자 모드 비밀번호 |

## 📁 6. 프로젝트 주요 폴더 및 파일
- `app.py`: Streamlit 메인 UI (파이프라인 통제, RAG, 팝업 채팅, 히스토리 관리)
- `data_agent/`: LangGraph 그래프·노드(analyzer → reporter → verifier), LLM 라우터, 데이터 로더, 집계/보고서(`excel_exporter.py`), UI 모듈
- `.session_db/`: 접속자별 SQLite DB (자동 생성·자동 정리, Git 제외)
- `history_real.json` / `history_sample.json`: 실무/샘플 분석 기록 (Git 제외)
- `sample_file/`: 실무진 시연 및 1초 체험을 위한 샘플 엑셀/워드 문서 보관 폴더
- `docs/`: 주간 보고서 및 상세 기획 문서 보관
