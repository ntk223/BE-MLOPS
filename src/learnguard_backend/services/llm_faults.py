"""Stand-in LLMs: the unconfigured client and the demo-only fault switch.

The fault switch is active only when ``LLM_FAULT_INJECTION_ENABLED=true`` and
``LLM_FAULT_MODE`` is set. It replaces the real client, so no provider call or
API key is needed to reproduce a failure path.
"""

import json
from collections.abc import Mapping, Sequence
from typing import Any

from learnguard_backend.services.llm import LLMConfigurationError, LLMResponse

FAULT_MODES = ("timeout", "invalid", "uncited")
UNSUPPLIED_FEATURE = "demo_fault_unsupplied_feature"


class UnconfiguredLLM:
    model_name = "unconfigured"

    def complete(self, messages: Sequence[Mapping[str, Any]], **options: Any) -> LLMResponse:
        raise LLMConfigurationError("llm_not_configured")


class FaultInjectingLLM:
    def __init__(self, mode: str) -> None:
        if mode not in FAULT_MODES:
            raise ValueError(f"LLM_FAULT_MODE must be one of: {', '.join(FAULT_MODES)}.")
        self.mode = mode
        self.model_name = f"fault-injection/{mode}"

    def complete(self, messages: Sequence[Mapping[str, Any]], **options: Any) -> LLMResponse:
        if self.mode == "timeout":
            raise TimeoutError("injected LLM timeout (LLM_FAULT_MODE=timeout)")
        if self.mode == "invalid":
            content = '{"injected invalid response":'
        else:
            # One payload satisfies both the brief and the chat reply schema.
            content = json.dumps(
                {
                    "summary": "[FAULT uncited] Tóm tắt giả lập.",
                    "reasons": [
                        {"text": "Reason không có trích dẫn.", "evidence_features": []},
                        {
                            "text": "Reason trích dẫn feature không tồn tại.",
                            "evidence_features": [UNSUPPLIED_FEATURE],
                        },
                    ],
                    "support_suggestions": [],
                    "limitations": [],
                    "direct_answer": "[FAULT uncited] Câu trả lời giả lập.",
                    "cited_features": [UNSUPPLIED_FEATURE],
                },
                ensure_ascii=False,
            )
        return LLMResponse(content=content, model=self.model_name)
