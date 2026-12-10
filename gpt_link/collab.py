"""Claude ↔ Codex(GPT) 상호 검토.

Claude 가 마케팅 초안을 쓰면 GPT(Codex) 가 비판적으로 검토하고,
Claude 는 지적을 하나씩 수용/반박한 뒤 수정본을 다시 보낸다.
GPT 는 같은 대화(스레드)에서 이전 지적이 반영됐는지, 반박이 타당한지 판단해
APPROVE(승인) 또는 REVISE(추가 수정)를 낸다.

라운드별 파일은 output/collab/<세션>/ 에 남는다.
  round1_draft.md   round1_codex.md   round2_notes.md   round2_draft.md   round2_codex.md ...
"""
from __future__ import annotations

import re
from pathlib import Path

REVIEWER_SYSTEM = (
    "너는 15년 경력의 온라인 마케팅 디렉터이자 까다로운 검토자다. "
    "상대(Claude)가 쓴 마케팅 결과물을 검토해 성과를 떨어뜨리는 문제를 찾아낸다. "
    "칭찬보다 문제 발견이 목적이지만, 근거 없는 트집이나 취향 차이는 지적하지 않는다. "
    "상대가 너의 지적을 반박하면 타당한지 공정하게 판단하고, 타당하면 인정한다. "
    "한국어로 답한다."
)

FORMAT_RULES = """\
답변은 반드시 아래 형식으로 작성:

## 총평
(2~3문장)

## 지적 사항
1. [중요도: 높음/중간/낮음] 문제 — 왜 문제인지 — 구체적 수정안(예시 문장 포함)
2. ...
(문제가 없으면 "없음")

## 잘된 점
- (유지해야 할 것만 짧게)

VERDICT: APPROVE 또는 VERDICT: REVISE
(중요도 '높음' 지적이 하나라도 남아 있으면 REVISE, 아니면 APPROVE. 마지막 줄에 한 번만 쓴다.)"""

CHECKLIST = """\
검토 기준:
- 타깃 적합성: 대상 고객의 상황·언어·고민에 맞는가
- 메시지: 핵심 가치(혜택)가 첫 문장/첫 화면에서 바로 전달되는가, 차별점이 분명한가
- 행동 유도(CTA): 다음 행동이 명확하고 마찰이 적은가
- 채널 적합성: 글자 수, 형식, 말투가 해당 채널(블로그/인스타/광고/상세페이지 등)에 맞는가
- 신뢰: 근거 없는 과장·단정, 확인되지 않은 수치가 없는가
- 위험: 표시광고법·의료/건강/금융 효능 단정, 경쟁사 비방, 플랫폼 정책 위반 소지
- 가독성: 문단 길이, 소제목, 불필요한 반복"""


def first_round_prompt(draft: str, goal: str = "") -> str:
    parts = ["Claude 가 작성한 마케팅 초안을 검토해 줘."]
    if goal:
        parts.append(f"[목표·조건]\n{goal}")
    parts += [CHECKLIST, f"[초안]\n{draft}", FORMAT_RULES]
    return "\n\n".join(parts)


def next_round_prompt(draft: str, notes: str = "") -> str:
    parts = ["Claude 가 너의 지적을 검토해 수정본을 보냈다."]
    if notes:
        parts.append(f"[Claude 의 응답 — 지적별 수용/반박]\n{notes}")
    parts += [
        f"[수정본]\n{draft}",
        "이전 지적이 제대로 반영됐는지 확인하고, Claude 가 반박한 항목은 근거가 타당하면 철회해 줘. "
        "수정 과정에서 새로 생긴 문제만 추가로 지적하고, 이미 해결된 내용을 다시 지적하지 마.",
        FORMAT_RULES,
    ]
    return "\n\n".join(parts)


_VERDICT = re.compile(r"VERDICT\s*[:：]\s*\**\s*(APPROVE|REVISE)", re.I)


def parse_verdict(text: str) -> str | None:
    found = _VERDICT.findall(text)
    return found[-1].upper() if found else None


def count_high(text: str) -> int:
    return len(re.findall(r"중요도\s*[:：]\s*높음(?!\s*/)", text))


def collab_dir(output_dir: str | Path, session: str) -> Path:
    return Path(output_dir) / "collab" / session
