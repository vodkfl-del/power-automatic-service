"""GPT 연결 명령줄.

  python -m gpt_link ping                         연결 확인 (짧은 질문 1회)
  python -m gpt_link ask "질문"                   한 번 묻고 답 출력
  python -m gpt_link ask -f 초안.txt "이 글 보완해줘"   파일 내용을 함께 보냄
  python -m gpt_link chat                         대화 모드 (맥락 유지, /exit 로 종료)
  python -m gpt_link chat --session 상품A         이전 대화 이어서 (output/gpt_sessions/상품A.jsonl)
  python -m gpt_link review 초안.md --session 텀블러 --goal "30대 직장인, 인스타 광고"
                                                  GPT 가 초안을 비판적으로 검토 (VERDICT: APPROVE/REVISE)
  python -m gpt_link review 수정본.md --session 텀블러 --notes 반영내역.md
                                                  같은 대화에서 수정본 재검토

  공통 옵션: --backend api|codex|web  --model gpt-5  --system "역할"
"""
from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path

from blog_agent.config import ROOT, load_config

from .backends import GPTError, make_backend
from .conversation import Conversation


def _default_config() -> str | None:
    p = ROOT / "config.yaml"
    return str(p) if p.exists() else None


def _session_path(cfg: dict, name: str | None) -> Path:
    name = name or time.strftime("%Y%m%d_%H%M%S")
    safe = "".join(c if c.isalnum() or c in "-_ " else "_" for c in name).strip() or "session"
    return Path(cfg["output_dir"]) / "gpt_sessions" / f"{safe}.jsonl"


def _open_conversation(cfg: dict, args) -> Conversation:
    g = cfg["gpt"]
    path = _session_path(cfg, args.session)
    if args.session and path.exists():
        conv = Conversation.load(path, max_turns=g["max_turns"])
        print(f"(이전 대화 {len(conv.dialog())}개 메시지를 이어서 진행: {path})")
        return conv
    return Conversation(system=args.system or g["system_prompt"], path=path, max_turns=g["max_turns"])


def _meta_line(conv: Conversation) -> str:
    m = conv.messages[-1].meta
    bits = [m.get("model") or m.get("backend", ""), f"{m.get('sec', '?')}초"]
    if m.get("tokens_in") is not None:
        bits.append(f"토큰 {m['tokens_in']}→{m['tokens_out']}")
    return " · ".join(b for b in bits if b)


def cmd_ping(cfg, args) -> int:
    conv = Conversation(system="짧게 답한다.")
    with make_backend(cfg, args.backend) as gpt:
        reply = conv.ask(gpt, "연결 확인입니다. '연결 성공' 이라고만 답해 주세요.")
    print(f"GPT 응답: {reply}\n({_meta_line(conv)})")
    return 0


def cmd_ask(cfg, args) -> int:
    question = " ".join(args.question)
    for f in args.file or []:
        question += f"\n\n[첨부: {Path(f).name}]\n{Path(f).read_text(encoding='utf-8')}"
    if not question.strip():
        print("질문을 입력하세요.")
        return 2
    conv = _open_conversation(cfg, args)
    with make_backend(cfg, args.backend) as gpt:
        print(conv.ask(gpt, question))
    print(f"\n({_meta_line(conv)} · 기록: {conv.path})", file=sys.stderr)
    return 0


def cmd_review(cfg, args) -> int:
    """Claude 초안 → GPT 비판 검토. 같은 세션으로 다시 부르면 다음 라운드(재검토)."""
    import shutil

    from .collab import (REVIEWER_SYSTEM, collab_dir, count_high, first_round_prompt,
                         next_round_prompt, parse_verdict)

    g = cfg["gpt"]
    path = _session_path(cfg, "collab-" + args.session)
    conv = (Conversation.load(path, max_turns=g["max_turns"]) if path.exists()
            else Conversation(system=REVIEWER_SYSTEM, path=path, max_turns=g["max_turns"]))
    round_no = sum(1 for m in conv.messages if m.role == "assistant") + 1

    draft = Path(args.draft).read_text(encoding="utf-8").strip()
    notes = Path(args.notes).read_text(encoding="utf-8").strip() if args.notes else ""
    if round_no == 1:
        prompt = first_round_prompt(draft, args.goal or "")
    else:
        prompt = next_round_prompt(draft, notes)

    out_dir = collab_dir(cfg["output_dir"], args.session)
    out_dir.mkdir(parents=True, exist_ok=True)
    if Path(args.draft).resolve() != (out_dir / f"round{round_no}_draft.md").resolve():
        shutil.copyfile(args.draft, out_dir / f"round{round_no}_draft.md")
    if notes and args.notes and Path(args.notes).resolve() != (out_dir / f"round{round_no}_notes.md").resolve():
        shutil.copyfile(args.notes, out_dir / f"round{round_no}_notes.md")

    with make_backend(cfg, args.backend) as gpt:
        reply = conv.ask(gpt, prompt)
    review_file = out_dir / f"round{round_no}_codex.md"
    review_file.write_text(reply, encoding="utf-8")

    verdict = parse_verdict(reply) or "UNKNOWN"
    print(reply)
    print(f"\n=== ROUND {round_no} | VERDICT: {verdict} | 중요도 높음 {count_high(reply)}개 | 저장: {review_file} ===")
    return 0


def _read_multiline() -> str | None:
    """한 줄 입력. 줄 끝이 \\ 이면 다음 줄까지 이어서 받는다."""
    lines = []
    prompt = "나> "
    while True:
        try:
            line = input(prompt)
        except EOFError:
            return None if not lines else "\n".join(lines)
        if line.endswith("\\"):
            lines.append(line[:-1])
            prompt = "..> "
            continue
        lines.append(line)
        return "\n".join(lines)


def cmd_chat(cfg, args) -> int:
    conv = _open_conversation(cfg, args)
    print("대화 모드 — 맥락이 유지됩니다. 여러 줄은 줄 끝에 \\  /history 기록 보기  /exit 종료")
    print(f"기록 파일: {conv.path}\n")
    with make_backend(cfg, args.backend) as gpt:
        while True:
            text = _read_multiline()
            if text is None or text.strip() in {"/exit", "/quit", "exit", "quit"}:
                break
            if not text.strip():
                continue
            if text.strip() == "/history":
                print(conv.transcript() + "\n")
                continue
            try:
                reply = conv.ask(gpt, text)
            except GPTError as e:
                print(f"[오류] {e}\n(같은 질문을 다시 보내면 재시도합니다)\n")
                continue
            print(f"\nGPT> {reply}\n   ({_meta_line(conv)})\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="gpt_link", description="GPT 연결 (마케팅 보완 작업용)")
    ap.add_argument("--config", default=_default_config(), help="설정 파일 (기본: config.yaml)")
    ap.add_argument("--backend", choices=["api", "codex", "web"], help="연결 방식 (기본: config 의 gpt.backend)")
    ap.add_argument("--model", help="모델 이름 (api 방식)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("ping", help="연결 확인")
    for name in ("ask", "chat"):
        p = sub.add_parser(name, help="한 번 묻기" if name == "ask" else "대화 모드")
        p.add_argument("--session", help="대화 이름 (같은 이름이면 이어서 진행)")
        p.add_argument("--system", help="GPT 역할 지정 (새 대화일 때)")
        if name == "ask":
            p.add_argument("-f", "--file", action="append", help="함께 보낼 텍스트 파일")
            p.add_argument("question", nargs="*")

    rv = sub.add_parser("review", help="GPT 가 초안을 비판적으로 검토 (Claude↔GPT 상호 보완)")
    rv.add_argument("draft", help="검토할 초안 파일")
    rv.add_argument("--session", required=True, help="검토 세션 이름 (같은 이름이면 다음 라운드)")
    rv.add_argument("--goal", help="목표·타깃·채널 등 조건 (1라운드)")
    rv.add_argument("--notes", help="지적별 수용/반박 내역 파일 (2라운드부터)")

    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    cfg = load_config(args.config)
    if args.model:
        cfg["gpt"]["model"] = args.model
        cfg["gpt"]["codex"]["model"] = args.model
    try:
        return {"ping": cmd_ping, "ask": cmd_ask, "chat": cmd_chat, "review": cmd_review}[args.cmd](cfg, args)
    except GPTError as e:
        print(f"[GPT 연결 실패] {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
