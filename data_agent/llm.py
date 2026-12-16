# data_agent/llm.py
import os
import re
import socket
import time
import urllib.error
import urllib.request
import json
from pathlib import Path
from dotenv import load_dotenv

ENV_PATH = Path(__file__).resolve().parent.parent / ".env"
load_dotenv(dotenv_path=ENV_PATH, override=True)


# ---------------- 호출 한도/타임아웃 설정 (.env로 조정 가능) ----------------
# Ollama 컨텍스트: 기존 4096 고정 -> 한국어 집계표+RAG가 쉽게 넘쳐 앞부분이 잘림. 프롬프트 길이에 맞춰 자동 확장.
#   2080Ti(11GB) 1장에서 8B Q4 모델 기준 16k 정도까지 무난. 더 크게 쓰려면 OLLAMA_NUM_CTX_MAX 조정.
OLLAMA_NUM_CTX_MIN = 4096
OLLAMA_NUM_CTX_MAX = int(os.getenv("OLLAMA_NUM_CTX_MAX", "16384"))
OLLAMA_TIMEOUT_SEC = float(os.getenv("OLLAMA_TIMEOUT_SEC", "600"))
CLOUD_TIMEOUT_SEC = float(os.getenv("LLM_CLOUD_TIMEOUT_SEC", "90"))
# Groq 무료 티어 TPM 한도 때문에 프롬프트를 줄이는 값 (기존 6000자 앞부분만 남기던 방식 -> 앞+뒤 보존)
GROQ_PROMPT_CHAR_LIMIT = int(os.getenv("GROQ_PROMPT_CHAR_LIMIT", "6000"))
# 클라우드: 일시 오류(429/5xx/timeout)로 실패한 모델 수가 이 값에 도달하면 중단 (기존: 목록 전체를 끝까지 시도)
CLOUD_MAX_TRANSIENT_FAILS = 2
CLOUD_MAX_MODELS_TRIED = 6


def _estimate_tokens(text: str) -> int:
    """보수적 토큰 추정: 한글 1자≈1토큰, 그 외 3자≈1토큰"""
    hangul = sum(1 for ch in text if "\uac00" <= ch <= "\ud7a3")
    return hangul + (len(text) - hangul) // 3 + 1


def _pick_num_ctx(prompt_text: str, num_predict: int) -> tuple[int, int, bool]:
    need = _estimate_tokens(prompt_text) + num_predict + 256
    ctx = max(OLLAMA_NUM_CTX_MIN, ((need + 1023) // 1024) * 1024)
    return min(ctx, OLLAMA_NUM_CTX_MAX), need, need > OLLAMA_NUM_CTX_MAX


def _middle_truncate(text: str, limit: int) -> str:
    """
    앞뒤 보존 자르기. 리포트 프롬프트는 맨 끝에 [사용자 질문]과 [필수 출력 목차]가 있어서
    prompt[:limit]처럼 뒤를 자르면 질문/목차가 먼저 사라짐 -> 가운데(집계표 일부)를 생략.
    """
    if len(text) <= limit:
        return text
    marker = "\n\n...(입력 길이 제한으로 중간 생략)...\n\n"
    tail = int(limit * 0.35)
    head = max(0, limit - tail - len(marker))
    return text[:head] + marker + text[-tail:]


def _shrink_prompt(text: str, limit: int) -> str:
    """
    길이 제한이 있을 때: 1) 우선순위가 낮은 '대표 항목 참고용 요약 샘플' 블록부터 제거,
    2) 그래도 길면 앞뒤 보존 가운데 생략. (집계표가 잘려 LLM이 '미기입 0건' 등으로 오판하는 것 방지)
    """
    if len(text) <= limit:
        return text
    text = re.sub(r"\[대표 항목 참고용 요약 샘플[^\]]*\]\n.*?(?=\n\n\[|\Z)", "", text, flags=re.S)
    return _middle_truncate(text, limit)


def _classify_cloud_error(e: Exception) -> str:
    """auth: 키 문제(즉시 중단) / model: 해당 모델 사용 불가(다음 모델) / transient: 한도·타임아웃·서버 오류"""
    s = f"{type(e).__name__} {e}".lower()
    code = getattr(e, "status_code", None) or getattr(e, "code", None)
    if code in (401, 403) or any(k in s for k in ("authentication", "api key not valid", "api_key_invalid", "invalid api key", "permission")):
        return "auth"
    if code in (400, 404) or any(k in s for k in ("not found", "not_found", "decommission", "does not exist", "not supported")):
        return "model"
    return "transient"


def _ollama_generate(base_url: str, payload: dict) -> dict:
    """Ollama /api/generate 호출. 연결 실패·5xx는 1회 재시도, 응답 시간 초과는 재시도하지 않음(이미 오래 기다림)."""
    model = payload.get("model", "")
    data = json.dumps(payload).encode("utf-8")
    for attempt in range(2):
        req = urllib.request.Request(
            f"{base_url}/api/generate", data=data,
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=OLLAMA_TIMEOUT_SEC) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="ignore")[:200]
            if e.code == 404:
                raise RuntimeError(f"Ollama에 '{model}' 모델이 없습니다. 서버에서 `ollama pull {model}` 실행 필요 ({body})") from e
            if e.code >= 500 and attempt == 0:
                time.sleep(2)
                continue
            raise RuntimeError(f"Ollama HTTP {e.code}: {body}") from e
        except (TimeoutError, socket.timeout) as e:
            raise RuntimeError(f"Ollama 응답 시간 초과 ({int(OLLAMA_TIMEOUT_SEC)}초). 입력을 줄이거나 OLLAMA_TIMEOUT_SEC 조정") from e
        except urllib.error.URLError as e:
            if isinstance(e.reason, (TimeoutError, socket.timeout)):
                raise RuntimeError(f"Ollama 응답 시간 초과 ({int(OLLAMA_TIMEOUT_SEC)}초)") from e
            if attempt == 0:
                time.sleep(2)
                continue
            raise RuntimeError(f"Ollama 서버 연결 실패 ({base_url}): {e.reason}. `ollama serve` 실행 여부 확인") from e
    raise RuntimeError("Ollama 호출 실패")


# LLM 호출이 실패했을 때 반환 텍스트 맨 앞에 붙는 표식 (reporter_node / chatflow에서 실패 여부 판별용)
LLM_FAILURE_MARKER = "⚠️ [LLM 호출 실패]"


def is_llm_failure(text: str) -> bool:
    """call_llm() 반환 텍스트가 실제 분석 결과가 아니라 실패 안내문인지 판별"""
    return LLM_FAILURE_MARKER in str(text or "")[:120]


# 화면 모델 선택 목록에서 맨 앞(기본 선택)에 올 모델 우선순위.
# .env의 LOCAL_MODEL_NAME이 있으면 그것이 최우선. 설치 안 된 모델은 건너뜀.
# (서버 PC는 .env 없이 운영 -> llama3.1 기본, 다음 qwen2.5:7b, gemma4:12b 순. 사용자 결정 2026-12-09)
PREFERRED_LOCAL_MODELS = [
    "llama3.1",
    "qwen2.5:7b",
    "qwen2.5-coder:7b",
    "gemma4:12b-it-q4_K_M",
    "qwen3:8b",
]
# 텍스트 생성이 안 되는 임베딩 전용 모델은 분석 모델 목록에서 제외 (예: bge-m3 -> 선택 시 오류)
_EMBEDDING_MODEL_KEYS = ("bge", "embed", "minilm", "e5-")


def _model_key(name: str) -> str:
    n = str(name).strip().lower()
    return n[:-7] if n.endswith(":latest") else n


def get_installed_ollama_models() -> list[str]:
    """
    Ollama에 실제 설치된 모델 목록 (선택 목록용). 맨 앞이 기본 선택.
    이전: 설치 목록 뒤에 미설치 추천 모델(qwen2.5-coder:7b 등)을 덧붙여서, 고르면 404 오류가 남.
          bge-m3 같은 임베딩 모델도 목록에 섞여 있었음.
    수정: Ollama가 응답하면 설치된 생성 모델만 보여 주고, LOCAL_MODEL_NAME -> PREFERRED_LOCAL_MODELS 순으로 앞에 정렬.
          Ollama에 연결이 안 될 때만 추천 목록을 그대로 보여 줌.
    """
    env_model = (os.getenv("LOCAL_MODEL_NAME") or "").strip()
    preferred = ([env_model] if env_model else []) + PREFERRED_LOCAL_MODELS
    try:
        base_url = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/")
        req = urllib.request.Request(f"{base_url}/api/tags", method="GET")
        with urllib.request.urlopen(req, timeout=1.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        installed = [m["name"] for m in data.get("models", []) if "name" in m]
        installed = [m for m in installed if not any(k in m.lower() for k in _EMBEDDING_MODEL_KEYS)]
        if not installed:
            return preferred
        ordered = []
        for p in preferred:
            for m in installed:
                if _model_key(m) == _model_key(p) and m not in ordered:
                    ordered.append(m)
        return ordered + [m for m in installed if m not in ordered]
    except Exception:
        return list(dict.fromkeys(preferred))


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
    num_predict: int | None = None,
) -> tuple[str, float]:
    """
    num_predict: 로컬 Ollama 최대 출력 토큰 (없으면 리포트용 기본값). 짧게 답하는 대화방은 작게 줘서
                 컨텍스트(num_ctx)·생성 시간을 줄임 (12/16 대화방 600초 시간 초과 대응)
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
            if not num_predict:
                num_predict = 2048 if mode == "local_ollama_fast" else 2500
            num_ctx, need_tokens, overflow = _pick_num_ctx(ollama_prompt, num_predict)

            base_url = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/")
            res_json = _ollama_generate(base_url, {
                "model": local_model,
                "prompt": ollama_prompt,
                "stream": False,
                "options": {
                    "temperature": 0.0,
                    "num_predict": num_predict,
                    "num_ctx": num_ctx,
                },
            })
            txt = str(res_json.get("response", "")).strip()
            if not txt:
                raise RuntimeError(f"Ollama가 빈 응답을 반환했습니다 (model={local_model})")

            notes = []
            if overflow:
                notes.append(f"> ⚠️ 입력이 약 {need_tokens:,}토큰으로 컨텍스트 한도({num_ctx:,})를 넘어 일부가 잘렸을 수 있습니다.")
            if res_json.get("done_reason") == "length":
                notes.append(f"> ⚠️ 출력 길이 한도(num_predict={num_predict})에 도달해 답변이 중간에 끊겼을 수 있습니다.")
            tag = "⚡초고속 1단계" if mode == "local_ollama_fast" else "🔒정밀 2단계"
            result = f"*(로컬 모델: `{local_model}` | {tag} | ctx {num_ctx:,})*\n\n" + ("\n".join(notes) + "\n\n" if notes else "") + txt

        # 3. Cloud: Groq (실시간 활성 모델 자동 탐색 및 404 모델 완전 배제)
        elif mode == "cloud_groq":
            if not groq_key:
                raise ValueError("Groq API 키가 없습니다 (.env의 GROQ_API_KEY 또는 사이드바 입력).")

            from openai import OpenAI
            # timeout 지정 + SDK 내장 재시도(429/5xx/연결 오류, 지수 백오프) 2회
            client = OpenAI(base_url="https://api.groq.com/openai/v1", api_key=groq_key, timeout=CLOUD_TIMEOUT_SEC, max_retries=2)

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
                "llama-3.1-8b-instant",
            ]
            if active_models:
                test_order = [m for m in preferred if m in active_models] + [
                    m for m in active_models if m not in preferred
                ]
            else:
                test_order = preferred

            safe_prompt = _shrink_prompt(prompt, GROQ_PROMPT_CHAR_LIMIT)
            result = None
            errors = []
            transient_fails = 0

            for m_name in test_order[:CLOUD_MAX_MODELS_TRIED]:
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
                    kind = _classify_cloud_error(e)
                    errors.append(f"{m_name}: {str(e)[:80]}")
                    if kind == "auth":
                        raise RuntimeError(f"Groq API 키 인증 실패: {str(e)[:120]}") from e
                    if kind == "transient":
                        transient_fails += 1
                        if transient_fails >= CLOUD_MAX_TRANSIENT_FAILS:
                            break
                    continue

            if result is None:
                raise RuntimeError(" | ".join(errors[-2:]) if errors else "사용 가능한 Groq 모델을 찾지 못했습니다.")

        # 4. Cloud: Google Gemini (기존과 동일)
        elif mode == "cloud_gemini":
            if not google_key:
                raise ValueError("Gemini API 키가 없습니다 (.env의 GOOGLE_API_KEY/GEMINI_API_KEY 또는 사이드바 입력).")

            from google import genai
            from google.genai import types as genai_types
            # timeout(ms) + 가능하면 SDK 재시도 옵션 사용 (구버전 SDK면 timeout만)
            try:
                http_opts = genai_types.HttpOptions(
                    timeout=int(CLOUD_TIMEOUT_SEC * 1000),
                    retry_options=genai_types.HttpRetryOptions(attempts=3),
                )
            except Exception:
                http_opts = genai_types.HttpOptions(timeout=int(CLOUD_TIMEOUT_SEC * 1000))
            client = genai.Client(api_key=google_key, http_options=http_opts)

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
            transient_fails = 0
            for m_name in test_order[:CLOUD_MAX_MODELS_TRIED]:
                try:
                    resp = client.models.generate_content(model=m_name, contents=gemini_prompt)
                    if resp and resp.text:
                        result = f"*(연결 모델: `{m_name}`)*\n\n" + resp.text
                        break
                except Exception as e:
                    last_err = e
                    kind = _classify_cloud_error(e)
                    if kind == "auth":
                        raise RuntimeError(f"Gemini API 키 인증 실패: {str(e)[:120]}") from e
                    if kind == "transient":
                        transient_fails += 1
                        if transient_fails >= CLOUD_MAX_TRANSIENT_FAILS:
                            break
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