import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

from gpt_link import ChatGPTWebBackend, Conversation, GPTBackend, GPTError, OpenAIAPIBackend
from gpt_link.backends import _explain_api_error


class EchoBackend(GPTBackend):
    def __init__(self):
        self.seen = []

    def complete(self, conv):
        msgs = [m.to_api() for m in conv.window()]
        self.seen.append(msgs)
        return f"답:{msgs[-1]['content']}", {"backend": "echo"}


class FailBackend(GPTBackend):
    def complete(self, conv):
        raise GPTError("boom")


def test_conversation_keeps_context_and_saves(tmp_path):
    path = tmp_path / "s.jsonl"
    conv = Conversation(system="마케터", path=path)
    gpt = EchoBackend()
    assert conv.ask(gpt, "문구 3개") == "답:문구 3개"
    conv.ask(gpt, "2번 짧게")
    assert [m["role"] for m in gpt.seen[-1]] == ["system", "user", "assistant", "user"]

    loaded = Conversation.load(path)
    assert [m.content for m in loaded.messages] == [m.content for m in conv.messages]
    assert loaded.last_reply() == "답:2번 짧게"


def test_failed_ask_does_not_leave_dangling_question(tmp_path):
    conv = Conversation(system="s", path=tmp_path / "s.jsonl")
    with pytest.raises(GPTError):
        conv.ask(FailBackend(), "q")
    assert [m.role for m in conv.messages] == ["system"]
    assert len((tmp_path / "s.jsonl").read_text(encoding="utf-8").splitlines()) == 1


def test_window_limits_turns():
    conv = Conversation(system="s", max_turns=1)
    gpt = EchoBackend()
    for q in ["a", "b", "c"]:
        conv.ask(gpt, q)
    assert [m["content"] for m in gpt.seen[-1]] == ["s", "c"]


def _fake_client(text="안녕", finish="stop"):
    calls = []

    def create(**kw):
        calls.append(kw)
        return SimpleNamespace(
            model=kw["model"],
            choices=[SimpleNamespace(message=SimpleNamespace(content=text), finish_reason=finish)],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=3),
        )
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    return client, calls


def test_api_backend_sends_full_history():
    client, calls = _fake_client()
    gpt = OpenAIAPIBackend(model="gpt-test", client=client)
    conv = Conversation(system="역할")
    conv.ask(gpt, "q1")
    conv.ask(gpt, "q2")
    assert calls[-1]["model"] == "gpt-test"
    assert [m["role"] for m in calls[-1]["messages"]] == ["system", "user", "assistant", "user"]
    assert "temperature" not in calls[-1]
    assert conv.messages[-1].meta["tokens_in"] == 10


def test_api_backend_empty_reply_is_error():
    client, _ = _fake_client(text="")
    with pytest.raises(GPTError):
        Conversation().ask(OpenAIAPIBackend(model="m", client=client), "q")


def test_missing_key_message(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(GPTError, match="OPENAI_API_KEY"):
        OpenAIAPIBackend(model="m")


def test_error_explanations():
    e = Exception("x")
    e.status_code = 401
    assert "API 키" in _explain_api_error(e)


def test_web_backend_first_message_includes_role_and_history():
    web = ChatGPTWebBackend(cfg={})
    conv = Conversation(system="마케터")
    from gpt_link.conversation import Message
    conv.messages += [Message("user", "이전 질문"), Message("assistant", "이전 답"), Message("user", "새 질문")]
    first = web._compose(conv)
    assert "[역할과 규칙]\n마케터" in first and "이전 답" in first and first.endswith("새 질문")
    web._sent = 4
    assert web._compose(conv) == "새 질문"


class _MockOpenAI(BaseHTTPRequestHandler):
    received = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _MockOpenAI.received.append((self.path, self.headers.get("Authorization"), body))
        out = json.dumps({
            "id": "c1", "object": "chat.completion", "created": 0, "model": body["model"],
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "연결 성공"}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


def test_real_openai_sdk_against_local_server(monkeypatch):
    pytest.importorskip("openai")
    for k in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(k, "127.0.0.1,localhost")
    srv = HTTPServer(("127.0.0.1", 0), _MockOpenAI)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        gpt = OpenAIAPIBackend(model="gpt-test", api_key="sk-test",
                               base_url=f"http://127.0.0.1:{srv.server_port}/v1", max_retries=0)
        conv = Conversation(system="역할")
        assert conv.ask(gpt, "ping") == "연결 성공"
        path, auth, body = _MockOpenAI.received[-1]
        assert path == "/v1/chat/completions" and auth == "Bearer sk-test"
        assert body["messages"][0] == {"role": "system", "content": "역할"}
    finally:
        srv.shutdown()


# --- Codex CLI -------------------------------------------------------------
import os
import stat
import sys

from gpt_link import CodexCLIBackend
from gpt_link.backends import parse_codex_events

FAKE_CODEX = r'''#!{python}
import json, os, sys
args = sys.argv[1:]
prompt = sys.stdin.read()
log = os.environ["FAKE_CODEX_LOG"]
with open(log, "a", encoding="utf-8") as f:
    f.write(json.dumps({{"args": args, "prompt": prompt}}, ensure_ascii=False) + "\n")
out = args[args.index("-o") + 1]
resume = "resume" in args
if resume and os.environ.get("FAKE_CODEX_LOST"):
    print(json.dumps({{"type": "turn.failed", "error": {{"message": "thread not found"}}}}))
    sys.exit(1)
if os.environ.get("FAKE_CODEX_AUTH"):
    print(json.dumps({{"type": "turn.failed", "error": {{"message": "401 Unauthorized"}}}}))
    sys.exit(1)
tid = args[-2] if resume else "thread-new"  # resume ... <thread_id> -
print(json.dumps({{"type": "thread.started", "thread_id": tid}}))
print(json.dumps({{"type": "error", "message": "Reconnecting... 1/5"}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": "답변:" + prompt.splitlines()[-1]}}}}))
print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 7, "output_tokens": 2}}}}))
open(out, "w", encoding="utf-8").write("답변:" + prompt.splitlines()[-1])
'''


@pytest.fixture
def fake_codex(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("POSIX 전용 가짜 실행 파일")
    exe = tmp_path / "codex"
    exe.write_text(FAKE_CODEX.format(python=sys.executable), encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_CODEX_LOG", str(log))

    def calls():
        return [json.loads(l) for l in log.read_text(encoding="utf-8").splitlines()]
    backend = CodexCLIBackend(command=str(exe), model="m1", workdir=tmp_path / "work")
    return backend, calls, monkeypatch


def test_parse_codex_events():
    out = "\n".join(json.dumps(e) for e in [
        {"type": "thread.started", "thread_id": "abc"},
        {"type": "error", "message": "Reconnecting... 1/5"},
        {"type": "item.completed", "item": {"type": "reasoning", "text": "생각"}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": " 최종 답 "}},
        {"type": "turn.completed", "usage": {"input_tokens": 3, "output_tokens": 1}},
    ]) + "\nnot json\n"
    r = parse_codex_events(out)
    assert r["thread_id"] == "abc" and r["text"] == "최종 답" and r["usage"]["output_tokens"] == 1
    assert r["failed"] is None


def test_codex_new_thread_then_resume(fake_codex, tmp_path):
    backend, calls, _ = fake_codex
    conv = Conversation(system="마케터", path=tmp_path / "s.jsonl")
    assert conv.ask(backend, "문구 3개") == "답변:문구 3개"
    assert conv.messages[-1].meta["codex_thread_id"] == "thread-new"
    first = calls()[0]
    assert first["args"][:2] == ["exec", "-C"] and "-m" in first["args"] and first["args"][-1] == "-"
    assert "[역할과 규칙]\n마케터" in first["prompt"]

    # 다른 실행(프로세스)에서 기록 파일로 이어도 같은 스레드를 resume
    conv2 = Conversation.load(tmp_path / "s.jsonl")
    conv2.ask(backend, "2번 짧게")
    second = calls()[1]
    assert second["args"][:2] == ["exec", "resume"] and "thread-new" in second["args"]
    assert second["prompt"].strip() == "2번 짧게"


def test_codex_lost_thread_falls_back_with_history(fake_codex):
    backend, calls, mp = fake_codex
    conv = Conversation(system="마케터")
    conv.ask(backend, "첫 질문")
    mp.setenv("FAKE_CODEX_LOST", "1")
    assert conv.ask(backend, "둘째 질문") == "답변:둘째 질문"
    last = calls()[-1]
    assert "resume" not in last["args"] and "[이전 대화 기록]" in last["prompt"] and "답변:첫 질문" in last["prompt"]


def test_codex_auth_error_hint(fake_codex):
    backend, _, mp = fake_codex
    mp.setenv("FAKE_CODEX_AUTH", "1")
    with pytest.raises(GPTError, match="codex login"):
        Conversation().ask(backend, "q")


def test_codex_missing_binary():
    with pytest.raises(GPTError, match="npm install -g @openai/codex"):
        CodexCLIBackend(command="definitely-not-codex-xyz")


# --- collab ----------------------------------------------------------------
from gpt_link.collab import count_high, first_round_prompt, next_round_prompt, parse_verdict


def test_parse_verdict_and_counts():
    text = "## 지적 사항\n1. [중요도: 높음] a\n2. [중요도: 낮음] b\n\nVERDICT: REVISE"
    assert parse_verdict(text) == "REVISE" and count_high(text) == 1
    assert parse_verdict("... **VERDICT: approve**") == "APPROVE"
    assert parse_verdict("판정 없음") is None


def test_round_prompts():
    p1 = first_round_prompt("초안본문", "30대 인스타")
    assert "30대 인스타" in p1 and "초안본문" in p1 and "VERDICT" in p1
    p2 = next_round_prompt("수정본문", "1. 반박 — 이유")
    assert "1. 반박 — 이유" in p2 and "수정본문" in p2 and "다시 지적하지 마" in p2


def test_review_command_rounds(fake_codex, tmp_path, monkeypatch, capsys):
    import gpt_link.__main__ as cli
    backend, calls, _ = fake_codex
    monkeypatch.setattr(cli, "make_backend", lambda cfg, kind=None: backend)
    cfg_file = tmp_path / "cfg.yaml"
    cfg_file.write_text(f"output_dir: {tmp_path / 'out'}\n", encoding="utf-8")
    draft = tmp_path / "draft.md"
    draft.write_text("초안 v1", encoding="utf-8")
    assert cli.main(["--config", str(cfg_file), "review", str(draft), "--session", "t", "--goal", "목표"]) == 0
    draft.write_text("초안 v2", encoding="utf-8")
    notes = tmp_path / "notes.md"
    notes.write_text("1. 수용", encoding="utf-8")
    assert cli.main(["--config", str(cfg_file), "review", str(draft), "--session", "t", "--notes", str(notes)]) == 0
    c = calls()
    assert "목표" in c[0]["prompt"] and "resume" in c[1]["args"] and "1. 수용" in c[1]["prompt"]
    out = tmp_path / "out" / "collab" / "t"
    assert (out / "round1_draft.md").read_text(encoding="utf-8") == "초안 v1"
    assert (out / "round2_draft.md").read_text(encoding="utf-8") == "초안 v2"
    assert (out / "round2_codex.md").exists() and (out / "round2_notes.md").exists()
    assert "ROUND 2" in capsys.readouterr().out
