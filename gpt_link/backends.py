"""GPT 연결 방식.

  api : OpenAI API (권장)
        - 안정적: 화면 변경·로그인 만료·셀렉터 문제 없음, 자동 재시도
        - 대화 전체를 매번 보내므로 여러 번 주고받는 보완 작업에 적합
        - 환경변수 OPENAI_API_KEY 필요 (사용량만큼 과금)
  web : 로그인된 ChatGPT 화면을 브라우저로 조작 (기존 blog_agent 의 크롬 세션 재사용)
        - API 키 없이 ChatGPT 구독으로 사용
        - 화면 구조가 바뀌면 selectors.yaml 수정 필요, 속도가 느림
"""
from __future__ import annotations

import logging
import os
import time
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .conversation import Conversation

log = logging.getLogger(__name__)


class GPTError(RuntimeError):
    """GPT 연결/응답 오류 (사용자에게 그대로 보여 줄 수 있는 메시지)."""


class GPTBackend:
    name = "base"

    def complete(self, conv: "Conversation") -> tuple[str, dict]:
        """대화의 마지막 user 메시지에 대한 답변과 메타정보(모델, 토큰 등)를 반환."""
        raise NotImplementedError

    def close(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


# ---------------------------------------------------------------------------
# OpenAI API
# ---------------------------------------------------------------------------
def load_dotenv(path: str | Path) -> None:
    """.env 파일의 KEY=VALUE 를 환경변수로 읽는다 (이미 설정된 값은 유지)."""
    path = Path(path)
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


class OpenAIAPIBackend(GPTBackend):
    name = "api"

    def __init__(self, model: str, api_key: str | None = None, base_url: str | None = None,
                 timeout_sec: float = 120, max_retries: int = 3,
                 temperature: float | None = None, max_output_tokens: int | None = None,
                 client=None):
        self.model = model
        self.temperature = temperature
        self.max_output_tokens = max_output_tokens
        if client is not None:  # 테스트용 주입
            self.client = client
            return
        api_key = api_key or os.environ.get("OPENAI_API_KEY")
        if not api_key:
            raise GPTError(
                "OPENAI_API_KEY 가 없습니다. 프로젝트 폴더의 .env 파일에 OPENAI_API_KEY=sk-... 를 넣거나 "
                "환경변수로 설정하세요. (API 키 없이 쓰려면 gpt.backend: web)"
            )
        try:
            from openai import OpenAI
        except ImportError as e:
            raise GPTError("openai 패키지가 없습니다: pip install -r requirements.txt") from e
        self.client = OpenAI(api_key=api_key, base_url=base_url or None,
                             timeout=timeout_sec, max_retries=max_retries)

    def complete(self, conv: "Conversation") -> tuple[str, dict]:
        params: dict = {"model": self.model, "messages": [m.to_api() for m in conv.window()]}
        if self.temperature is not None:
            params["temperature"] = self.temperature
        if self.max_output_tokens:
            params["max_completion_tokens"] = self.max_output_tokens

        started = time.time()
        try:
            resp = self.client.chat.completions.create(**params)
        except Exception as e:  # noqa: BLE001
            raise GPTError(_explain_api_error(e)) from e

        choice = resp.choices[0]
        text = (choice.message.content or "").strip()
        if not text:
            raise GPTError(f"GPT 가 빈 응답을 보냈습니다 (finish_reason={choice.finish_reason}).")
        meta = {"backend": self.name, "model": getattr(resp, "model", self.model),
                "finish_reason": choice.finish_reason, "sec": round(time.time() - started, 1)}
        usage = getattr(resp, "usage", None)
        if usage is not None:
            meta["tokens_in"] = getattr(usage, "prompt_tokens", None)
            meta["tokens_out"] = getattr(usage, "completion_tokens", None)
        if choice.finish_reason == "length":
            log.warning("GPT 응답이 길이 제한으로 잘렸습니다. gpt.max_output_tokens 를 늘리세요.")
        return text, meta


def _explain_api_error(e: Exception) -> str:
    status = getattr(e, "status_code", None)
    kind = type(e).__name__
    hints = {
        401: "API 키가 올바르지 않습니다. OPENAI_API_KEY 를 확인하세요.",
        403: "이 키로는 해당 모델/기능을 쓸 권한이 없습니다.",
        404: "모델 이름이 잘못되었거나 접근 권한이 없습니다. config.yaml 의 gpt.model 을 확인하세요.",
        429: "요청 한도 초과 또는 크레딧 부족입니다. OpenAI 결제/사용량 페이지를 확인하세요.",
    }
    if status in hints:
        return f"{hints[status]} ({kind} {status}: {e})"
    if "Connection" in kind or "Timeout" in kind:
        return f"OpenAI 서버에 연결하지 못했습니다. 인터넷/프록시를 확인하세요. ({kind}: {e})"
    return f"GPT API 오류 ({kind}: {e})"


# ---------------------------------------------------------------------------
# ChatGPT 웹 화면 (브라우저 자동화)
# ---------------------------------------------------------------------------
class ChatGPTWebBackend(GPTBackend):
    """로그인된 ChatGPT 화면에서 한 대화창을 유지하며 주고받는다.

    웹 화면은 대화 기록을 스스로 갖고 있으므로 매번 새 메시지만 보낸다.
    첫 메시지에는 역할(system)과, 이전 실행에서 이어 온 대화가 있다면 그 요약 기록을 함께 붙인다.
    """
    name = "web"

    def __init__(self, cfg: dict, timeout_sec: float = 300, stable_sec: float = 5.0):
        self.cfg = cfg
        self.timeout_sec = timeout_sec
        self.stable_sec = stable_sec
        self._stack = ExitStack()
        self._provider = None
        self._sent = 0  # 이 브라우저 대화창에 이미 반영된 대화 메시지 수

    def _open(self):
        if self._provider is None:
            from blog_agent.browser import open_context
            from blog_agent.providers import ChatGPTProvider
            context = self._stack.enter_context(open_context(self.cfg))
            debug_dir = Path(self.cfg["output_dir"]) / "gpt_sessions" / "_debug"
            self._provider = ChatGPTProvider(context, self.cfg["selectors"], debug_dir)
            self._provider.new_chat()
        return self._provider

    def _compose(self, conv: "Conversation") -> str:
        dialog = conv.dialog()  # 마지막은 이번 user 메시지
        new_question = dialog[-1].content
        if self._sent > 0:
            return new_question
        parts = []
        if conv.system:
            parts.append(f"[역할과 규칙]\n{conv.system}")
        earlier = dialog[:-1]
        if earlier:
            names = {"user": "나", "assistant": "GPT"}
            history = "\n\n".join(f"{names[m.role]}: {m.content}" for m in earlier)
            parts.append(f"[이전 대화 기록]\n{history}")
        if not parts:
            return new_question
        parts.append(f"[이번 요청]\n{new_question}")
        return "\n\n".join(parts)

    def complete(self, conv: "Conversation") -> tuple[str, dict]:
        from blog_agent.providers import ProviderError
        provider = self._open()
        started = time.time()
        try:
            reply = provider.ask(self._compose(conv), self.timeout_sec, self.stable_sec)
        except ProviderError as e:
            provider.debug("gpt_link_err")
            raise GPTError(f"ChatGPT 화면 응답 실패: {e} (로그인 상태 확인: python -m blog_agent chrome)") from e
        except Exception as e:  # noqa: BLE001
            provider.debug("gpt_link_err")
            raise GPTError(f"ChatGPT 화면 조작 오류: {e}") from e
        text = reply.text.strip()
        if not text:
            raise GPTError("ChatGPT 화면에서 빈 응답을 읽었습니다. selectors.yaml 의 chatgpt.response 를 확인하세요.")
        self._sent = len(conv.dialog()) + 1  # 이번 질문 + 답변
        return text, {"backend": self.name, "sec": round(time.time() - started, 1)}

    def close(self) -> None:
        if self._provider is not None:
            self._provider.close()
            self._provider = None
        self._stack.close()


# ---------------------------------------------------------------------------
def make_backend(cfg: dict, backend: str | None = None) -> GPTBackend:
    g = cfg["gpt"]
    kind = backend or g["backend"]
    if kind == "api":
        load_dotenv(g.get("env_file") or "")
        return OpenAIAPIBackend(
            model=g["model"],
            base_url=g.get("base_url") or None,
            timeout_sec=g["timeout_sec"],
            max_retries=g["max_retries"],
            temperature=g.get("temperature"),
            max_output_tokens=g.get("max_output_tokens"),
        )
    if kind == "web":
        return ChatGPTWebBackend(cfg, timeout_sec=g["web_timeout_sec"])
    raise GPTError(f"알 수 없는 gpt.backend: {kind!r} (api 또는 web)")
