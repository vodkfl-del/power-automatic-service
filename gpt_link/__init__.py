"""GPT 연결 모듈.

온라인 마케팅 작업에서 GPT 와 여러 번 주고받으며 결과물을 보완하기 위한 기본 연결 계층.

  from gpt_link import Conversation, make_backend
  conv = Conversation(system="너는 온라인 마케팅 전문가다.")
  gpt = make_backend(cfg)            # api(OpenAI API) / codex(Codex CLI) / web(ChatGPT 브라우저)
  print(conv.ask(gpt, "20대 대상 텀블러 광고 문구 3개"))
  print(conv.ask(gpt, "2번을 더 짧게"))   # 앞 대화 맥락 유지
"""
from .backends import (
    GPTBackend,
    GPTError,
    OpenAIAPIBackend,
    ChatGPTWebBackend,
    CodexCLIBackend,
    make_backend,
)
from .conversation import Conversation, Message

__all__ = [
    "Conversation", "Message",
    "GPTBackend", "GPTError", "OpenAIAPIBackend", "ChatGPTWebBackend", "CodexCLIBackend", "make_backend",
]
