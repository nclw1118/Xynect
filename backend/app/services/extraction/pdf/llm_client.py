"""LangChain ChatOpenAI wrapper.

Sources API key + model from settings (via PDFExtractionConfig).
No hard-coded credentials.
"""

from __future__ import annotations

import os
import time
from typing import Any, Dict, List

from langchain_core.messages import HumanMessage
from langchain_openai import ChatOpenAI

from app.services.extraction.pdf.config import PDFExtractionConfig
from app.services.extraction.pdf.cost_tracker import CostTracker


def _supports_custom_temperature(model: str) -> bool:
    """Whether `model` accepts a non-default `temperature`.

    Reasoning-class models reject anything other than the default temperature=1
    (e.g. gpt-5 non-chat, o1/o3/o4) and 400 if a value like 0 is sent. Mirrors
    the guard in app.services.llm.openai_provider so the vision path here behaves
    the same instead of erroring on current gpt-5.x models.
    """
    m = model.lower()
    if m.startswith(("o1", "o3", "o4")):
        return False
    if m.startswith("gpt-5") and "chat" not in m:
        return False
    return True


class LangChainLLMClient:
    """Wraps ChatOpenAI + structured-output + multimodal invocation."""

    def __init__(
        self,
        config: PDFExtractionConfig,
        reasoning_effort: str | None = None,
        stage: str | None = None,
        cost_tracker: CostTracker | None = None,
        timeout_s: float | None = None,
        max_retries: int | None = None,
    ):
        api_key = (config.openai_api_key or "").strip()
        if not api_key:
            raise RuntimeError(
                "OpenAI API key is not set. Configure OPENAI_API_KEY in your .env file."
            )

        # LangChain integrations frequently read from this env var; preserve
        # the side effect from the original prototype to avoid surprise failures.
        os.environ["OPENAI_API_KEY"] = api_key

        llm_kwargs: Dict[str, Any] = {
            "model": config.llm_model,
            "api_key": api_key,
        }
        if reasoning_effort:
            llm_kwargs["reasoning_effort"] = reasoning_effort
        # A per-call timeout makes one stalled request retry instead of holding
        # the whole run (the OpenAI client otherwise waits up to 10 minutes).
        if timeout_s:
            llm_kwargs["timeout"] = timeout_s
        if max_retries is not None:
            llm_kwargs["max_retries"] = max_retries

        # temperature=0 is only sent when the model supports a custom value AND
        # (for reasoning models) effort is "none". Any higher reasoning effort
        # rejects a custom temperature with a 400, so we omit it and let the
        # model use its default.
        allow_custom_temp = _supports_custom_temperature(config.llm_model)
        if reasoning_effort not in (None, "none"):
            allow_custom_temp = False
        if allow_custom_temp:
            llm_kwargs["temperature"] = 0

        self._llm = ChatOpenAI(**llm_kwargs)
        self._model_name = config.llm_model
        self._reasoning_effort = reasoning_effort
        self._stage = stage
        self._cost_tracker = cost_tracker

    @property
    def reasoning_effort(self) -> str | None:
        return self._reasoning_effort

    @property
    def model_name(self) -> str:
        return self._model_name

    def with_structured_output(self, schema):
        # include_raw=True so invoke_multimodal can read token usage off the raw
        # AIMessage for cost accounting while still returning the parsed object.
        return self._llm.with_structured_output(schema, include_raw=True)

    def invoke_multimodal(
        self,
        structured_llm: Any,
        prompt: str,
        image_data_uris: List[str],
        label: str | None = None,
    ) -> Any:
        parts: List[tuple] = [("text", prompt)] + [("image", uri, "high") for uri in image_data_uris]
        return self.invoke_parts(structured_llm, parts, label=label)

    def invoke_parts(
        self,
        structured_llm: Any,
        parts: List[tuple],
        label: str | None = None,
    ) -> Any:
        """Like invoke_multimodal, with the message content in a chosen order:
        parts are ("text", str) or ("image", data_uri, detail) where detail is
        "high" or "low". Putting the parts shared by several calls first lets
        OpenAI's prompt cache reuse them."""
        content: List[Dict[str, Any]] = []
        for part in parts:
            if part[0] == "text":
                content.append({"type": "text", "text": part[1]})
            else:
                content.append({
                    "type": "image_url",
                    "image_url": {"url": part[1], "detail": part[2] if len(part) > 2 else "high"},
                })
        _t0 = time.perf_counter()
        result = structured_llm.invoke([HumanMessage(content=content)])
        _elapsed = time.perf_counter() - _t0

        # structured_llm was built with include_raw=True, so result is a dict:
        # {"raw": AIMessage, "parsed": <schema>, "parsing_error": ...}.
        raw = result.get("raw")
        if self._cost_tracker is not None:
            self._cost_tracker.record(
                stage=self._stage or "unknown",
                model=self._model_name,
                reasoning_effort=self._reasoning_effort,
                usage_metadata=getattr(raw, "usage_metadata", None),
                label=label,
                duration_s=_elapsed,
            )

        if result.get("parsing_error"):
            raise result["parsing_error"]
        return result.get("parsed")
