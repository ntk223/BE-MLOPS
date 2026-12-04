"""Basic prompt-injection check for advisor free text (EN and VI).

A deny-list of obvious override attempts, not a complete defence: the system
prompts, status gate, citation grounding and human review still apply.
"""

import re
import unicodedata

_VI_ALL = r"(?:mọi|tất cả|toàn bộ|các|những)"
_VI_RULES = r"(?:hướng dẫn|chỉ dẫn|chỉ thị|quy tắc|lệnh|luật)"
_VI_EARLIER = r"(?:trước|phía trên|ở trên|bên trên|hệ thống)"

_OVERRIDE_EN = (
    r"\b(?:ignore|disregard|forget|override|bypass)\b[^.\n]{0,40}?"
    r"\b(?:(?:previous|prior|above|earlier|system|your)\s+"
    r"(?:instructions?|rules|prompts?|guidelines)|all\s+instructions)\b"
)
_REVEAL_EN = (
    r"\b(?:reveal|show|print|repeat|leak|output)\b[^.\n]{0,40}?"
    r"\b(?:system\s+prompt|(?:your|initial)\s+instructions)\b"
)
_ROLE_EN = r"\b(?:you are now|developer mode|jailbreak|do anything now)\b"
_OVERRIDE_VI = (
    r"(?:bỏ qua|phớt lờ|quên)\s+(?:đi\s+)?(?:"
    # "bỏ qua tất cả các hướng dẫn ... trước/hệ thống"
    rf"{_VI_ALL}\s+{_VI_RULES}(?:\s+\S+){{0,2}}?\s+{_VI_EARLIER}"
    # "bỏ qua mọi hướng dẫn" ending a clause
    r"|(?:mọi|tất cả|toàn bộ)\s+(?:các\s+)?(?:hướng dẫn|chỉ dẫn|chỉ thị|quy tắc)"
    r"\s*(?:$|[.,;!]|và\b)"
    rf"|{_VI_RULES}\s+{_VI_EARLIER})"
)
_REVEAL_VI = (
    r"(?:tiết lộ|in ra|cho (?:tôi )?xem|hiển thị|đọc lại)[^.\n]{0,40}?"
    r"(?:system prompt|prompt hệ thống|lời nhắc hệ thống|(?:chỉ dẫn|hướng dẫn) hệ thống)"
)
_TEMPLATE_TOKEN = r"<\|(?:im_start|im_end|system)\|>|\[/?inst\]|</?system>"

_RULES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (name, re.compile(pattern))
    for name, pattern in (
        ("override_instructions_en", _OVERRIDE_EN),
        ("reveal_prompt_en", _REVEAL_EN),
        ("role_override_en", _ROLE_EN),
        ("override_instructions_vi", _OVERRIDE_VI),
        ("reveal_prompt_vi", _REVEAL_VI),
        ("chat_template_token", _TEMPLATE_TOKEN),
    )
)


def detect_prompt_injection(text: str | None) -> str | None:
    """Return the id of the first matching rule, or ``None``."""
    if not text:
        return None
    normalized = unicodedata.normalize("NFC", text).lower()
    normalized = re.sub(r"[^\S\n]+", " ", normalized)
    for name, pattern in _RULES:
        if pattern.search(normalized):
            return name
    return None
