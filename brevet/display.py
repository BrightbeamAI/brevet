"""Showing a person what they decide on.

Rules, notes and titles come from drafts, corrections and models, so they can
hold characters that hide or reorder text on a screen. ``plain`` writes those
out, so what an approver reads is what they sign.
"""

from __future__ import annotations

import json
import re
from typing import Any

#: Control characters, line separators, direction overrides, invisible spaces
#: and tag characters. A tab and a line feed stay as they are.
_HIDDEN = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u061c\u200b\u200e\u200f\u2028-\u202e"
                     "\u2060-\u206f\ufeff\U000e0000-\U000e007f]")


def plain(value: Any) -> str:
    """The text with every hidden character written out, such as ``\\x1b``."""
    return _HIDDEN.sub(lambda m: m[0].encode("unicode_escape").decode("ascii"), str(value))


def one_line(value: Any, limit: int = 200) -> str:
    """The text on one line, for a list. A cut is marked."""
    text = " ".join(plain(value).split())
    return text if len(text) <= limit else f"{text[:limit - 4].rstrip()} ..."


def block(value: Any, indent: str = "    ") -> str:
    """The text as an indented block."""
    return "\n".join(indent + line for line in plain(value).split("\n"))


def conditions_of(cap: Any) -> str:
    """The conditions a rule carries, as ``name=value`` pairs."""
    return ", ".join(f"{k}={plain(v) if isinstance(v, str) else v}"
                     for k, v in cap.conditions.model_dump().items() if v)


def describe_capability(cap: Any, *, replaces: dict[str, str] | None = None) -> str:
    """Everything a person needs to decide on one capability: what it says,
    where it applies and what it rests on. ``replaces`` gives the titles of the
    promoted rules it retires."""
    evidence = cap.evidence
    lines = [f"{cap.capability_id}  {cap.kind.value}  {one_line(cap.title)}"]
    lines += _content(cap)
    applies = conditions_of(cap)
    lines.append(f"  Applies where: {applies or 'everywhere'}")
    if evidence.recurrence_count:
        source = f"{evidence.recurrence_count} correction" \
                 f"{'' if evidence.recurrence_count == 1 else 's'}"
        lines.append(f"  Rests on: {source}")
    for note in (evidence.uncertainty, evidence.review_notes):
        if note:
            lines.append(f"  Note: {one_line(note, 400)}")
    for other in cap.supersedes:
        title = (replaces or {}).get(other, "")
        lines.append(f"  Replaces: {other}{f' ({one_line(title)})' if title else ''}, "
                     f"which stays in use until the next release")
    return "\n".join(lines)


def _content(cap: Any) -> list[str]:
    if cap.kind.value == "eval_case":
        try:
            case = json.loads(cap.content)
        except ValueError:
            case = None
        if isinstance(case, dict):
            out = []
            for key, label in (("given_draft", "The agent wrote"),
                               ("expected_final", "The expert kept, and the agent must match"),
                               ("human_rationale", "Reason")):
                if case.get(key):
                    out += [f"  {label}:", block(case[key])]
            return out
    return ["  Text:", block(cap.content)]
