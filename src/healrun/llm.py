"""LLM access behind one interface: Groq for real runs, fakes for tests and dry runs.

``LLMClient.propose_selector`` returns the raw model output (a string). Parsing
and validation are deliberately not the LLM layer's job: every response is
untrusted and has to pass the healer's gates.
"""

from __future__ import annotations

import json
import os
import random
import re
import time
from collections.abc import Callable, Sequence
from typing import Protocol

from .models import Action, Candidate, HealRequest

DEFAULT_MODEL = "llama-3.3-70b-versatile"
MAX_OUTPUT_TOKENS = 400

_STOPWORDS = {
    "the",
    "a",
    "an",
    "to",
    "in",
    "on",
    "of",
    "and",
    "or",
    "for",
    "by",
    "with",
    "this",
    "that",
    "it",
    "is",
    "be",
    "press",
    "click",
    "clicking",
    "enter",
    "field",
    "data",
    "test",
    "true",
    "false",
    "css",
    "type",
    "value",
    "href",
    "class",
    "http",
    "https",
    "www",
    "input",
    "textarea",
    "select",
    "name",
    "role",
    "placeholder",
    "aria",
    "label",
    "text",
    "near",
    "tag",
}

_UNFILLABLE_TYPES = {"submit", "button", "checkbox", "radio", "file", "hidden", "image", "reset"}


class LLMError(RuntimeError):
    """Raised when the model cannot be called or returns nothing usable."""


class LLMClient(Protocol):
    """The only thing the healer knows about a model."""

    model: str

    def propose_selector(self, request: HealRequest) -> str:
        """Return the model's raw proposal text for ``request``."""
        ...


class GroqClient:
    """Groq chat-completions client with retry/backoff on rate limits and 5xx."""

    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        *,
        max_retries: int = 4,
        backoff_base_s: float = 2.0,
        temperature: float = 0.0,
        timeout_s: float = 30.0,
    ) -> None:
        key = api_key or os.environ.get("GROQ_API_KEY", "")
        if not key:
            raise LLMError(
                "GROQ_API_KEY is not set. Copy .env.example to .env and add your key, "
                "or run with --llm fake."
            )
        try:
            from groq import Groq
        except ImportError as exc:  # pragma: no cover - dependency is declared
            raise LLMError("the 'groq' package is not installed") from exc

        self.model = model or os.environ.get("GROQ_MODEL") or DEFAULT_MODEL
        self.max_retries = max_retries
        self.backoff_base_s = backoff_base_s
        self.temperature = temperature
        self.call_count = 0
        self.total_usage: dict[str, int] = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        }
        self._client = Groq(api_key=key, timeout=timeout_s)

    def propose_selector(self, request: HealRequest) -> str:
        # Deferred import: the healer imports this module, so importing it at
        # module scope would create a cycle.
        from .healer import build_messages

        messages = build_messages(request)
        delay = self.backoff_base_s
        last_error: Exception | None = None

        for attempt in range(1, self.max_retries + 1):
            try:
                response = self._client.chat.completions.create(
                    model=self.model,
                    messages=messages,  # type: ignore[arg-type]
                    temperature=self.temperature,
                    max_tokens=MAX_OUTPUT_TOKENS,
                )
            except Exception as exc:
                last_error = exc
                if attempt == self.max_retries or not _is_retryable(exc):
                    raise LLMError(f"Groq request failed: {exc}") from exc
                time.sleep(delay + random.uniform(0, delay / 4))
                delay *= 2
                continue

            self.call_count += 1
            usage = getattr(response, "usage", None)
            if usage is not None:
                for field in self.total_usage:
                    self.total_usage[field] += int(getattr(usage, field, 0) or 0)
            content = response.choices[0].message.content
            if not content:
                raise LLMError("Groq returned an empty completion")
            return content

        raise LLMError(f"Groq request failed after retries: {last_error}")


def _is_retryable(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None)
    if status in {429, 500, 502, 503, 504}:
        return True
    name = type(exc).__name__
    return any(marker in name for marker in ("RateLimit", "APIConnection", "APITimeout"))


class FakeLLMClient:
    """Scripted client: pops one response per call, then fails loudly."""

    model = "fake:scripted"

    def __init__(self, responses: Sequence[str | Callable[[HealRequest], str]]) -> None:
        self._responses = list(responses)
        self.requests: list[HealRequest] = []

    def propose_selector(self, request: HealRequest) -> str:
        self.requests.append(request)
        if not self._responses:
            raise LLMError(
                f"FakeLLMClient has no scripted response left (call #{len(self.requests)})"
            )
        response = self._responses.pop(0)
        return response(request) if callable(response) else response


class HeuristicLLMClient:
    """Deterministic offline stand-in used by ``bench --dry-run``.

    It scores candidates by token overlap with the step intent, so the benchmark
    harness can be exercised without spending API calls. Its numbers are not a
    measurement of any real model.
    """

    model = "fake:heuristic-token-overlap-v2"

    def __init__(self) -> None:
        self.requests: list[HealRequest] = []

    def propose_selector(self, request: HealRequest) -> str:
        self.requests.append(request)
        usable = [
            candidate
            for candidate in request.candidates
            if candidate.visible and _can_perform(request.action, candidate)
        ]
        if not usable:
            return json.dumps(
                {
                    "eid": None,
                    "selector": "",
                    "confidence": 0.0,
                    "reason": "no visible candidate can perform the action",
                }
            )
        scored = sorted(
            ((self._score(request, candidate), candidate) for candidate in usable),
            key=lambda pair: (-pair[0], pair[1].eid),
        )
        score, best = scored[0]
        confidence = round(min(0.95, 0.4 + 0.1 * score), 2)
        return json.dumps(
            {
                "eid": best.eid,
                "selector": best.selector,
                "confidence": confidence,
                "reason": f"offline heuristic: token overlap {score}",
            }
        )

    @staticmethod
    def _score(request: HealRequest, candidate: Candidate) -> int:
        # Semantic labels count double; ids and names often contain keywords by
        # accident (every cart button has "cart" in its id).
        fields: list[tuple[str, int]] = [(candidate.text, 2), (candidate.context, 2)]
        for key, value in candidate.attrs.items():
            weight = 2 if key in {"aria-label", "placeholder"} else 1
            fields.append((value, weight))
        # The failed selector is stronger evidence of identity than the prose
        # intent, so its tokens count double.
        tokens: dict[str, int] = {token: 1 for token in _tokens(request.intent)}
        for token in _tokens(request.failed_selector):
            tokens[token] = 2
        score = 0
        for token, token_weight in tokens.items():
            # One token counts once per element (its best field), so an element
            # cannot win merely by repeating a keyword in id, name and text.
            best = 0
            for value, weight in fields:
                if value and token in value.lower():
                    best = max(best, weight)
            score += best * token_weight
        return score


def _can_perform(action: Action, candidate: Candidate) -> bool:
    if action is Action.FILL:
        if candidate.tag == "textarea":
            return True
        return (
            candidate.tag == "input"
            and candidate.attrs.get("type", "text") not in _UNFILLABLE_TYPES
        )
    if action is Action.SELECT:
        return candidate.tag == "select"
    if action is Action.CLICK:
        if candidate.tag in {"button", "a"}:
            return True
        if candidate.attrs.get("role") == "button":
            return True
        return (
            candidate.tag == "input"
            and candidate.attrs.get("type") in {"submit", "button", "checkbox", "radio"}
        )
    return True


def _tokens(text: str) -> list[str]:
    tokens = re.findall(r"[a-z0-9_]+", text.lower())
    return [token for token in tokens if len(token) > 2 and token not in _STOPWORDS]
