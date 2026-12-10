"""GPT 연결 방식.

  api : OpenAI API (권장)
        - 안정적: 화면 변경·로그인 만료·셀렉터 문제 없음, 자동 재시도
        - 대화 전체를 매번 보내므로 여러 번 주고받는 보완 작업에 적합
        - 환경변수 OPENAI_API_KEY 필요 (사용량만큼 과금)
  codex : OpenAI Codex CLI (`codex exec`) 를 하위 프로세스로 실행
        - `codex login` 한 번으로 ChatGPT 구독 또는 API 키 사용, 화면 조작 없음
        - Codex 스레드를 이어 가며 대화 (resume)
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


def compose_with_context(conv: "Conversation", extra_rules: str = "") -> str:
    """대화 기록을 스스로 기억하는 상대(ChatGPT 화면, Codex 스레드)에 보낼 첫 메시지.

    역할(system)과, 이전 실행에서 이어 온 대화 기록을 이번 요청 앞에 붙인다.
    """
    dialog = conv.dialog()  # 마지막은 이번 user 메시지
    new_question = dialog[-1].content
    parts = []
    rules = "\n\n".join(x for x in (conv.system, extra_rules) if x)
    if rules:
        parts.append(f"[역할과 규칙]\n{rules}")
    earlier = dialog[:-1]
    if earlier:
        names = {"user": "나", "assistant": "GPT"}
        history = "\n\n".join(f"{names[m.role]}: {m.content}" for m in earlier)
        parts.append(f"[이전 대화 기록]\n{history}")
    if not parts:
        return new_question
    parts.append(f"[이번 요청]\n{new_question}")
    return "\n\n".join(parts)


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
        if self._sent > 0:
            return conv.dialog()[-1].content
        return compose_with_context(conv)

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
# Codex CLI
# ---------------------------------------------------------------------------
CODEX_RULES = (
    "이 대화는 마케팅 문구·기획에 대한 텍스트 답변만 필요하다. "
    "명령 실행이나 파일 읽기/수정 없이 답변 본문만 바로 작성한다."
)


class CodexCLIBackend(GPTBackend):
    """OpenAI Codex CLI(`codex exec`)로 GPT 와 대화한다.

    - `codex login` 으로 ChatGPT 계정 로그인(구독 사용량) 또는 API 키 로그인을 그대로 사용
    - 첫 질문은 새 Codex 스레드를 만들고, 이후 질문은 `codex exec resume <스레드ID>` 로 같은 스레드에 이어 보낸다
    - 스레드 ID 는 답변 메타정보(codex_thread_id)로 대화 기록(jsonl)에 저장되므로 --session 으로 다음에 다시 이어진다
    - 읽기 전용 샌드박스 + 빈 작업 폴더에서 실행해 프로젝트 파일을 건드리지 않는다
    """
    name = "codex"

    def __init__(self, command: str = "codex", model: str = "", workdir: str | Path = ".",
                 sandbox: str = "read-only", timeout_sec: float = 300, extra_args: list[str] | None = None,
                 env: dict | None = None):
        import shutil
        resolved = shutil.which(command)  # Windows 의 codex.cmd 도 찾는다
        if not resolved:
            raise GPTError(
                f"Codex CLI({command}) 를 찾지 못했습니다. 설치: npm install -g @openai/codex → 로그인: codex login "
                "(경로가 다르면 config.yaml 의 gpt.codex.command 에 지정)"
            )
        self.command = resolved
        self.model = model
        self.workdir = Path(workdir)
        self.sandbox = sandbox
        self.timeout_sec = timeout_sec
        self.extra_args = list(extra_args or [])
        self.env = env

    # -- 명령 구성 ----------------------------------------------------------
    def _args(self, thread_id: str | None, out_file: Path) -> list[str]:
        common = ["--json", "--skip-git-repo-check", "-o", str(out_file),
                  "-c", 'approval_policy="never"', "-c", f'sandbox_mode="{self.sandbox}"']
        if self.model:
            common += ["-m", self.model]
        common += self.extra_args
        if thread_id:
            return [self.command, "exec", "resume", *common, thread_id, "-"]
        return [self.command, "exec", "-C", str(self.workdir), *common, "-"]

    @staticmethod
    def _thread_of(conv: "Conversation") -> str | None:
        for m in reversed(conv.messages):
            if m.role == "assistant":
                return m.meta.get("codex_thread_id")
        return None

    # -- 실행 ---------------------------------------------------------------
    def _run(self, prompt: str, thread_id: str | None) -> dict:
        import subprocess
        import tempfile
        self.workdir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "last_message.txt"
            env = {**os.environ, **(self.env or {})}
            try:
                proc = subprocess.run(self._args(thread_id, out_file), input=prompt, capture_output=True,
                                      text=True, encoding="utf-8", errors="replace",
                                      timeout=self.timeout_sec, cwd=self.workdir, env=env)
            except subprocess.TimeoutExpired as e:
                raise GPTError(
                    f"Codex 응답 시간 초과 ({self.timeout_sec}초). 인터넷 연결과 로그인 상태(codex login status)를 "
                    "먼저 확인하고, 답변이 긴 작업이라면 gpt.codex.timeout_sec 를 늘리세요."
                ) from e
            result = parse_codex_events(proc.stdout)
            if out_file.exists() and out_file.read_text(encoding="utf-8").strip():
                result["text"] = out_file.read_text(encoding="utf-8").strip()
        result["returncode"] = proc.returncode
        result["stderr"] = proc.stderr
        return result

    def complete(self, conv: "Conversation") -> tuple[str, dict]:
        started = time.time()
        thread_id = self._thread_of(conv)
        if thread_id:
            res = self._run(conv.dialog()[-1].content, thread_id)
            if not res["text"]:
                log.warning("Codex 스레드 %s 를 이어가지 못해 새 스레드로 대화 기록을 보냅니다: %s",
                            thread_id, _codex_reason(res))
                thread_id = None
        if not thread_id:
            res = self._run(compose_with_context(conv, CODEX_RULES), None)
        if not res["text"]:
            raise GPTError(_codex_hint(_codex_reason(res)))
        meta = {"backend": self.name, "codex_thread_id": res["thread_id"] or thread_id,
                "sec": round(time.time() - started, 1)}
        if self.model:
            meta["model"] = self.model
        usage = res.get("usage") or {}
        if usage:
            meta["tokens_in"] = usage.get("input_tokens")
            meta["tokens_out"] = usage.get("output_tokens")
        return res["text"], meta


def parse_codex_events(stdout: str) -> dict:
    """`codex exec --json` 출력(JSONL 이벤트)에서 스레드 ID, 마지막 답변, 사용량, 오류를 뽑는다.

    "error" 이벤트는 재연결 안내처럼 치명적이지 않은 것도 있으므로 기록만 하고,
    실패 여부는 turn.failed 와 답변 유무로 판단한다.
    """
    import json
    out = {"thread_id": None, "text": "", "usage": None, "failed": None, "errors": []}
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        t = ev.get("type")
        if t == "thread.started":
            out["thread_id"] = ev.get("thread_id")
        elif t == "item.completed":
            item = ev.get("item") or {}
            if item.get("type") == "agent_message" and item.get("text"):
                out["text"] = item["text"].strip()
            elif item.get("type") == "error":
                out["errors"].append(item.get("message", ""))
        elif t == "turn.completed":
            out["usage"] = ev.get("usage")
        elif t == "turn.failed":
            out["failed"] = (ev.get("error") or {}).get("message") or "turn.failed"
        elif t == "error":
            out["errors"].append(ev.get("message", ""))
    return out


def _codex_reason(res: dict) -> str:
    if res.get("failed"):
        return res["failed"]
    if res.get("errors"):
        return res["errors"][-1]
    tail = [l for l in (res.get("stderr") or "").splitlines() if l.strip()][-3:]
    return " / ".join(tail) or f"종료 코드 {res.get('returncode')}"


def _codex_hint(reason: str) -> str:
    low = reason.lower()
    if any(k in low for k in ("401", "unauthorized", "login", "not logged", "auth")):
        return f"Codex 로그인이 필요합니다. 터미널에서 codex login 을 실행하세요. ({reason})"
    if any(k in low for k in ("429", "rate limit", "usage limit", "quota")):
        return f"Codex 사용 한도에 도달했습니다. 잠시 후 다시 시도하거나 요금제를 확인하세요. ({reason})"
    if "model" in low and any(k in low for k in ("not found", "not supported", "unknown", "does not exist")):
        return f"모델 이름을 확인하세요 (config.yaml 의 gpt.codex.model, 비우면 Codex 기본 모델). ({reason})"
    if any(k in low for k in ("connect", "network", "dns", "proxy", "stream disconnected")):
        return f"OpenAI 서버에 연결하지 못했습니다. 인터넷/프록시를 확인하세요. ({reason})"
    return f"Codex 응답 실패: {reason}"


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
    if kind == "codex":
        c = g["codex"]
        return CodexCLIBackend(command=c["command"], model=c.get("model") or "", workdir=c["workdir"],
                               sandbox=c["sandbox"], timeout_sec=c["timeout_sec"],
                               extra_args=c.get("extra_args") or [])
    raise GPTError(f"알 수 없는 gpt.backend: {kind!r} (api, web, codex)")
