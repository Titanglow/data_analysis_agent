# data_agent/llm.py
import os
import time
import urllib.request
import json
from pathlib import Path
from dotenv import load_dotenv

ENV_PATH = Path(__file__).resolve().parent.parent / ".env"
load_dotenv(dotenv_path=ENV_PATH, override=True)


# LLM 호출이 실패했을 때 반환 텍스트 맨 앞에 붙는 표식 (reporter_node / chatflow에서 실패 여부 판별용)
LLM_FAILURE_MARKER = "⚠️ [LLM 호출 실패]"


def is_llm_failure(text: str) -> bool:
    """call_llm() 반환 텍스트가 실제 분석 결과가 아니라 실패 안내문인지 판별"""
    return LLM_FAILURE_MARKER in str(text or "")[:120]


def get_installed_ollama_models() -> list[str]:
    """로컬 PC의 Ollama에 실제 설치된 모델 목록을 조회하고, 추천 모델 목록을 함께 반환합니다."""
    default_models = [
        "llama3.1",
        "qwen2.5-coder:7b",
        "qwen3:8b",
        "qwen3:4b",
        "qwen2.5:3b",
        "llama3.1:8b"]
    try:
        base_url = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/")
        req = urllib.request.Request(f"{base_url}/api/tags", method="GET")
        with urllib.request.urlopen(req, timeout=1.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            installed = [m["name"] for m in data.get("models", []) if "name" in m]
            for m in default_models:
                if m not in installed:
                    installed.append(m)
            return installed if installed else default_models
    except Exception:
        return default_models


def _fallback_report(mode_label: str, reason: str) -> str:
    """
    LLM 호출 실패 안내문.
    (이전에는 '5M1E 원인 가설' 등 실제 분석처럼 보이는 고정 문장을 반환해서
     실패가 정상 리포트로 엑셀/워드/히스토리에 저장되는 문제가 있었음 -> 실패임을 명확히 표시만 함)
    """
    return (
        f"> {LLM_FAILURE_MARKER} `{mode_label}`\n"
        f"> - **사유:** `{reason}`\n"
        "> - 이 내용은 AI 분석 결과가 아닙니다. 모델 실행 상태 / API 키 / 네트워크를 확인한 뒤 다시 실행해 주세요."
    )


def call_llm(
    prompt: str,
    mode: str = "mock",
    knowledge_context: str = "",
    api_keys: dict | None = None,
    local_model: str | None = None,
) -> tuple[str, float]:
    """
    api_keys: {"groq": "...", "gemini": "..."} - 사용자 세션(사이드바)에서 입력한 키.
              os.environ에 쓰면 서버의 모든 사용자가 같은 키를 쓰게 되므로 인자로만 전달받음.
              비어 있으면 .env / 환경변수 값을 사용.
    local_model: 사용자 세션에서 고른 Ollama 모델명 (없으면 LOCAL_MODEL_NAME 환경변수)
    """
    start_time = time.time()
    load_dotenv(dotenv_path=ENV_PATH, override=False)

    keys = api_keys or {}
    groq_key = (keys.get("groq") or os.getenv("GROQ_API_KEY") or "").strip()
    # 화면/README는 'Gemini 키', 코드는 GOOGLE_API_KEY를 읽어 키가 무시되던 문제 -> 두 이름 모두 허용
    google_key = (keys.get("gemini") or os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY") or "").strip()
    local_model = (local_model or os.getenv("LOCAL_MODEL_NAME") or "qwen2.5-coder:7b").strip()

    try:
        # 1. 테스트 모드 (Mock)
        if mode == "mock":
            time.sleep(0.2)
            result = (
                "### 1. 핵심 추세 (일자·주차·시간대별 흐름)\n"
                "- 데이터 로드, 차트 시각화 및 엑셀 추출 파이프라인이 정상 작동 중입니다.\n\n"
                "### 2. 주요 이상 항목 및 불량 유형 분류\n"
                "- 테스트 모드에서는 이상 징후를 시뮬레이션으로 점검합니다.\n\n"
                "### 3. 원인 가설 (5M1E 관점 단계별 추론)\n"
                "- 세부 원인은 자료로는 확인 불가하나 공정 조건 편차일 가능성이 있습니다.\n\n"
                "### 4. 실무 조치 제안 (시점별 로드맵 및 R&R)\n"
                "- **즉시 조치(24시간 내):** [품질팀] 실제 분석 시 Ollama, Gemini, Groq 모드를 선택해 실행하세요.\n"
                "- **근본 대책(1개월 내):** [생산기술팀] 정기 데이터 모니터링 체계를 유지하세요."
            )

        # 2. 로컬 Ollama (RAG 타임아웃 방지를 위해 Timeout 시간을 600초로 대폭 늘림)
        elif mode in ("local_ollama", "local_ollama_fast"):
            sys_prompt = "당신은 사내 데이터 분석 전문가입니다. 요청된 데이터를 보고 분석 리포트를 작성하세요."
            if knowledge_context:
                sys_prompt += f"\n\n[사내 규정 및 참고 지식 (RAG)]\n반드시 아래 규정을 참고하여 작성하세요.\n{knowledge_context}"

            ollama_prompt = f"{sys_prompt}\n\n[사용자 요청]\n{prompt}"
            num_predict = 2048 if mode == "local_ollama_fast" else 2500

            payload = json.dumps({
                "model": local_model,
                "prompt": ollama_prompt,
                "stream": False,
                "options": {
                    "temperature": 0.0,
                    "num_predict": num_predict,
                    "num_ctx": 4096,
                },
            }).encode("utf-8")

            base_url = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")
            req = urllib.request.Request(
                f"{base_url}/api/generate",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )

            # [해결] 기존 timeout 180초 -> RAG 대응 600초(10분)로 넉넉하게 연장
            with urllib.request.urlopen(req, timeout=600.0) as resp:
                res_json = json.loads(resp.read().decode("utf-8"))
                txt = res_json.get("response", "").strip()
                tag = "⚡초고속 1단계" if mode == "local_ollama_fast" else "🔒정밀 2단계"
                result = f"*(로컬 모델: `{local_model}` | {tag})*\n\n" + txt

        # 3. Cloud: Groq (실시간 활성 모델 자동 탐색 및 404 모델 완전 배제)
        elif mode == "cloud_groq":
            if not groq_key:
                raise ValueError("Groq API 키가 없습니다 (.env의 GROQ_API_KEY 또는 사이드바 입력).")

            from openai import OpenAI
            client = OpenAI(base_url="https://api.groq.com/openai/v1", api_key=groq_key)

            sys_prompt = "당신은 사내 데이터 분석 전문가입니다. 요청된 데이터를 보고 분석 리포트를 작성하세요."
            if knowledge_context:
                sys_prompt += f"\n\n[사내 규정 및 참고 지식 (RAG)]\n반드시 아래 규정을 참고하여 작성하세요.\n{knowledge_context}"

            active_models = []
            skip_keywords = ["whisper", "tts", "guard", "safeguard", "embed", "playai", "orpheus", "allam"]
            try:
                model_list = client.models.list()
                for m in model_list.data:
                    m_id = getattr(m, "id", "")
                    if m_id and not any(k in m_id.lower() for k in skip_keywords):
                        active_models.append(m_id)
            except Exception:
                pass

            # [해결] 확실히 살아있는 가장 범용적인 모델 2개만 선호 리스트에 배치
            preferred = [
                "llama-3.3-70b-versatile",
                "mixtral-8x7b-32768"
            ]
            if active_models:
                test_order = [m for m in preferred if m in active_models] + [
                    m for m in active_models if m not in preferred
                ]
            else:
                test_order = preferred

            safe_prompt = prompt[:6000]
            result = None
            errors = []

            for m_name in test_order:
                try:
                    resp = client.chat.completions.create(
                        model=m_name,
                        messages=[
                            {"role": "system", "content": sys_prompt},
                            {"role": "user", "content": safe_prompt}
                        ],
                        temperature=0.0,
                        max_tokens=2048,
                    )
                    content = resp.choices[0].message.content
                    if content:
                        result = f"*(연결 모델: `Groq / {m_name}`)*\n\n" + content
                        break
                except Exception as e:
                    errors.append(f"{m_name}: {str(e)[:60]}")
                    continue

            if result is None:
                raise RuntimeError(" | ".join(errors[:2]) if errors else "사용 가능한 Groq 모델을 찾지 못했습니다.")

        # 4. Cloud: Google Gemini (기존과 동일)
        elif mode == "cloud_gemini":
            if not google_key:
                raise ValueError("Gemini API 키가 없습니다 (.env의 GOOGLE_API_KEY/GEMINI_API_KEY 또는 사이드바 입력).")

            from google import genai
            client = genai.Client(api_key=google_key)

            sys_prompt = "당신은 사내 데이터 분석 전문가입니다. 요청된 데이터를 보고 분석 리포트를 작성하세요."
            if knowledge_context:
                sys_prompt += f"\n\n[사내 규정 및 참고 지식 (RAG)]\n반드시 아래 규정을 참고하여 작성하세요.\n{knowledge_context}"

            gemini_prompt = f"{sys_prompt}\n\n[사용자 요청]\n{prompt}"

            candidate_models = []
            try:
                for m in client.models.list():
                    m_name = getattr(m, "name", "")
                    if "gemini" in m_name.lower() and "embedding" not in m_name.lower():
                        candidate_models.append(m_name)
            except Exception:
                pass

            preferred = [
                "models/gemini-3.1-flash-lite",
                "models/gemini-3-flash-preview",
                "models/gemini-2.5-flash",
                "models/gemini-2.0-flash",
                "models/gemini-1.5-flash",
            ]
            test_order = preferred + [m for m in candidate_models if m not in preferred]

            result = None
            last_err = None
            for m_name in test_order:
                try:
                    resp = client.models.generate_content(model=m_name, contents=gemini_prompt)
                    if resp and resp.text:
                        result = f"*(연결 모델: `{m_name}`)*\n\n" + resp.text
                        break
                except Exception as e:
                    last_err = e
                    continue

            if result is None:
                raise RuntimeError(f"호출 가능한 Gemini 모델 없음 ({last_err})")

        else:
            raise ValueError(f"지원하지 않는 모드입니다: {mode}")

    except Exception as e:
        elapsed = round(time.time() - start_time, 2)
        return _fallback_report(mode, f"{type(e).__name__}: {str(e)[:200]}"), elapsed

    elapsed = round(time.time() - start_time, 2)
    return result, elapsed