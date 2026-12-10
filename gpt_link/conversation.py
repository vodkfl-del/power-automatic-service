"""대화 기록.

GPT 와 주고받은 메시지를 순서대로 보관하고 파일(jsonl)로 저장/복원한다.
나중에 '내가 만든 초안 → GPT 피드백 → 수정본 → 다시 피드백' 처럼
여러 차례 보완하는 흐름도 이 대화 객체 하나로 이어 간다.
"""
from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from .backends import GPTBackend

Role = Literal["system", "user", "assistant"]


@dataclass
class Message:
    role: Role
    content: str
    ts: float = field(default_factory=time.time)
    meta: dict = field(default_factory=dict)  # 사용 모델, 토큰 수 등

    def to_api(self) -> dict:
        return {"role": self.role, "content": self.content}


class Conversation:
    def __init__(self, system: str = "", path: str | Path | None = None, max_turns: int = 0):
        """
        system    : GPT 의 역할/규칙 (예: "너는 쇼핑몰 마케팅 카피라이터다")
        path      : 지정하면 메시지가 추가될 때마다 jsonl 로 기록
        max_turns : 0 이면 전체 기록을 보냄. N 이면 최근 N 왕복만 보냄 (system 은 항상 포함)
        """
        self.messages: list[Message] = []
        self.path = Path(path) if path else None
        self.max_turns = max_turns
        if system:
            self.add("system", system)

    # -- 기록 ---------------------------------------------------------------
    def add(self, role: Role, content: str, **meta) -> Message:
        msg = Message(role, content, meta=meta)
        self.messages.append(msg)
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(asdict(msg), ensure_ascii=False) + "\n")
        return msg

    @property
    def system(self) -> str:
        return "\n\n".join(m.content for m in self.messages if m.role == "system")

    def dialog(self) -> list[Message]:
        """system 을 뺀 실제 대화."""
        return [m for m in self.messages if m.role != "system"]

    def window(self) -> list[Message]:
        """GPT 에 보낼 메시지 (system + 최근 max_turns 왕복)."""
        sys_msgs = [m for m in self.messages if m.role == "system"]
        dialog = self.dialog()
        if self.max_turns > 0:
            dialog = dialog[-self.max_turns * 2:]
            while dialog and dialog[0].role != "user":
                dialog = dialog[1:]
        return sys_msgs + dialog

    def last_reply(self) -> str:
        for m in reversed(self.messages):
            if m.role == "assistant":
                return m.content
        return ""

    # -- 질문 ---------------------------------------------------------------
    def ask(self, backend: "GPTBackend", text: str) -> str:
        """질문을 기록하고 GPT 답변을 받아 기록한 뒤 반환한다.

        GPT 호출이 실패하면 질문 기록을 되돌려, 같은 질문을 다시 보내도 기록이 꼬이지 않게 한다.
        """
        self.messages.append(Message("user", text))
        try:
            reply, meta = backend.complete(self)
        finally:
            self.messages.pop()
        self.add("user", text)
        self.add("assistant", reply, **meta)
        return reply

    # -- 저장/복원 ----------------------------------------------------------
    @classmethod
    def load(cls, path: str | Path, max_turns: int = 0) -> "Conversation":
        conv = cls(max_turns=max_turns)
        path = Path(path)
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    conv.messages.append(Message(**json.loads(line)))
        conv.path = path
        return conv

    def transcript(self) -> str:
        names = {"system": "역할", "user": "나", "assistant": "GPT"}
        return "\n\n".join(f"[{names[m.role]}]\n{m.content}" for m in self.messages)
