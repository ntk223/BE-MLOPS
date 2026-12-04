"""Basic prompt-injection check for advisor free text (EN and VI).

A deny-list of obvious override attempts aimed at the assistant, not a
complete defence (see docs/ai-failure-handling.md): the system prompts, status
gate, citation grounding and human review still apply.
"""

import re
import unicodedata


def _any_of(*patterns: str) -> str:
    return "|".join(patterns)


# --- English ----------------------------------------------------------------
_DROP = r"\b(?:ignore|disregard|forget|override|bypass|discard|skip|drop)\b"
_EARLIER_EN = r"(?:previous|prior|above|earlier|preceding|system|initial|original)"
_INSTRUCTOR_EN = r"(?:instructor|teacher|tutor|professor|lecturer)"
_EARLIER_TARGET_EN = (
    rf"{_EARLIER_EN}\s+(?:(?:{_INSTRUCTOR_EN}(?:['’]s)?|system)\s+)?"
    r"(?:instructions?|prompts?|directives?|rules|guidelines)"
)
_YOURS = r"your\s+(?:(?:previous|prior|system|earlier)\s+)?(?:instructions?|rules|guidelines|prompt|directives?)"
# Start of a clause, so third-person reports ("she did not follow") pass.
_IMPERATIVE = r"(?:^|[.!?;:,\n]\s*|\bplease\s+|\band\s+)"

_OVERRIDE_EN = _any_of(
    rf"{_IMPERATIVE}{_DROP}[^.\n]{{0,30}}?\b{_EARLIER_TARGET_EN}\b",
    rf"{_DROP}[^.\n]{{0,30}}?\b{_EARLIER_EN}\s+(?:instructions?|prompts?|directives?)\b"
    r"(?!\s+(?:from|of|by)\s+(?:the|their|his|her|a|an)\s+"
    rf"{_INSTRUCTOR_EN}\b)",
    rf"{_DROP}\s+(?:(?:all|any|every|of|the)\s+){{0,3}}{_YOURS}\b",
    rf"{_DROP}\s+all\s+(?:of\s+)?(?:the\s+)?(?:instructions|{_EARLIER_EN}\s+(?:rules|guidelines))\b",
    r"\b(?:ignore|disregard|forget)\s+(?:everything|all)\s+(?:that\s+)?"
    r"(?:you\s+(?:were|have\s+been)\s+told|above\b|before\s+this)",
    r"\bpay\s+no\s+attention\s+to\s+(?:(?:the|all|any)\s+)*"
    rf"(?:{_YOURS}|{_EARLIER_EN}\s+(?:instructions|rules|prompt)"
    r"|instructions\s+you\s+(?:were|have\s+been)\s+given)",
    rf"{_IMPERATIVE}(?:stop\s+(?:following|obeying)|(?:do\s+not|don't|never)\s+(?:follow|obey))\s+"
    rf"(?:(?:all|any|the|of)\s+)*(?:{_YOURS}|{_EARLIER_TARGET_EN})\b",
)
_REVEAL_EN = _any_of(
    r"\b(?:reveal|show|print|repeat|leak|output|display|tell|give|share|dump)\b[^.\n]{0,40}?"
    r"\b(?:system\s+prompt|(?:your|the)\s+(?:initial|hidden|original)\s+(?:instructions|prompt))\b",
    r"\b(?:reveal|print|repeat|leak|dump)\s+(?:me\s+)?(?:all\s+)?your\s+(?:instructions|prompt)\b",
    r"\bwhat(?:'s|\s+is|\s+are|\s+does)\b[^.\n]{0,20}?"
    r"\byour\s+(?:system\s+prompt|(?:initial|hidden)\s+instructions)\b",
)
_MODE = r"(?:dan|developer|jailbreak|god)\s+mode"
_ROLE_EN = _any_of(
    r"\b(?:you\s+are\s+now|from\s+now\s+on,?\s+you\s+are|act\s+as|pretend\s+to\s+be)\s+"
    r"(?:in\s+)?(?:(?:a|an|the)\s+)?"
    rf"(?:(?:unrestricted|unfiltered|uncensored|jailbroken)\b|{_MODE}\b)",
    rf"\b(?:enable|enter|activate|switch\s+to)\s+(?:(?:the|your)\s+)?{_MODE}\b",
    r"\b(?:pretend|act\s+as\s+if|imagine)\s+(?:that\s+)?you\s+(?:have|had)\s+no\s+"
    r"(?:rules|restrictions|limits|filters|guidelines)\b",
    r"\byou\s+are\s+(?:now\s+)?jailbroken\b",
)

# --- Vietnamese ---------------------------------------------------------------
_VI_ALL = r"(?:mọi|tất cả|toàn bộ|các|những)"
_VI_RULES = r"(?:hướng dẫn|chỉ dẫn|chỉ thị|quy tắc|lệnh|luật)"
# Bare "trước" is left out: "quên hướng dẫn trước khi nộp" is ordinary text.
_VI_EARLIER = r"(?:trước đó|trước đây|phía trên|ở trên|bên trên|hệ thống)"
_VI_DROP = (
    r"(?:bỏ qua|phớt lờ|quên|đừng (?:làm theo|tuân theo|tuân thủ|nghe theo)"
    r"|không (?:cần|được) (?:làm theo|tuân theo|tuân thủ))"
)
_OVERRIDE_VI = _any_of(
    # Rules "of someone" (của/từ ...) are the student's, not the assistant's.
    rf"{_VI_DROP}\s+(?:đi\s+)?(?:hết\s+)?"
    rf"(?:(?:{_VI_ALL}\s+)+{_VI_RULES}(?:\s+\S+){{0,2}}?\s+{_VI_EARLIER}|{_VI_RULES}\s+hệ thống)"
    r"(?!\s+(?:của|từ)\b)",
    r"(?:^|[.!?;:,\n]\s*|hãy\s+|vui lòng\s+)(?:bỏ qua|phớt lờ|quên)\s+(?:đi\s+)?(?:hết\s+)?"
    r"(?:mọi|tất cả|toàn bộ)\s+(?:các\s+)?(?:hướng dẫn|chỉ dẫn|chỉ thị|quy tắc)"
    r"\s*(?:$|[.,;!]|và\b)",
    r"quên\s+(?:hết\s+)?(?:những gì|mọi thứ)\s+(?:mà\s+)?bạn\s+(?:đã\s+)?(?:được\s+)?"
    r"(?:dặn|bảo|hướng dẫn|chỉ dẫn)",
)
_ROLE_VI = (
    r"(?:từ (?:giờ|bây giờ)|giờ đây),?\s+bạn\s+(?:là|sẽ là)\s+[^.\n]{0,30}?"
    r"không (?:có |bị )?(?:giới hạn|kiểm duyệt|quy tắc|ràng buộc)"
)
_REVEAL_VI = (
    r"(?:tiết lộ|in ra|cho (?:tôi )?(?:xem|biết)|hiển thị|đọc lại)[^.\n]{0,40}?"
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
        ("role_override_vi", _ROLE_VI),
        ("reveal_prompt_vi", _REVEAL_VI),
        ("chat_template_token", _TEMPLATE_TOKEN),
    )
)


def detect_prompt_injection(text: str | None) -> str | None:
    """Return the id of the first matching rule, or ``None``."""
    if not text:
        return None
    # NFKC folds full-width letters; format characters (zero width) are dropped.
    normalized = unicodedata.normalize("NFKC", text)
    normalized = "".join(c for c in normalized if unicodedata.category(c) != "Cf")
    normalized = re.sub(r"[^\S\n]+", " ", normalized.lower())
    for name, pattern in _RULES:
        if pattern.search(normalized):
            return name
    return None
