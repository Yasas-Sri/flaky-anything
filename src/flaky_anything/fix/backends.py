"""Model backends for the fix agent. Any provider: Claude via the Anthropic SDK (extra
`[agent]`), everything else (OpenAI, Gemini, Ollama, OpenRouter, Groq, vLLM, LM Studio...)
via the OpenAI-compatible chat-completions API over stdlib HTTP.

Choose with FLAKY_ANYTHING_MODEL=<provider>/<model>, e.g. `anthropic/claude-opus-5-5`,
`openai/gpt-5`, `gemini/gemini-2.5-pro`, `ollama/llama3.1`. FLAKY_ANYTHING_BASE_URL and
FLAKY_ANYTHING_API_KEY override the endpoint and key (any OpenAI-compatible server)."""

import json
import os
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import PurePosixPath
from typing import Any, Protocol

from pydantic import BaseModel, ValidationError, field_validator

from flaky_anything.errors import FlakyAnythingError

MODEL_ENV, BASE_URL_ENV, API_KEY_ENV = (
    "FLAKY_ANYTHING_MODEL",
    "FLAKY_ANYTHING_BASE_URL",
    "FLAKY_ANYTHING_API_KEY",
)
MAX_TOKENS = 64_000  # full new file contents; streamed, so no HTTP timeout
TIMEOUT_S = 600.0
RETRY_CODES = (429, 503)
RETRY_WAITS = (5.0, 15.0, 45.0)
MAX_WAIT_S = 120.0

# provider -> (OpenAI-compatible base URL, env var holding its key or None)
OPENAI_COMPATIBLE: dict[str, tuple[str, str | None]] = {
    "openai": ("https://api.openai.com/v1", "OPENAI_API_KEY"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY"),
    "ollama": ("http://localhost:11434/v1", None),
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY"),
    "custom": ("", None),  # needs FLAKY_ANYTHING_BASE_URL
}
PROVIDERS = ("anthropic", *OPENAI_COMPATIBLE)


class FileChange(BaseModel):
    path: str
    new_content: str

    @field_validator("path")
    @classmethod
    def _inside_project(cls, v: str) -> str:
        p = PurePosixPath(v)
        if not v or p.is_absolute() or ".." in p.parts or "\\" in v:
            raise ValueError(f"path must be relative and inside the project: {v!r}")
        return v


class Patch(BaseModel):
    files: list[FileChange]
    explanation: str
    touches_production_code: bool


class Backend(Protocol):
    name: str

    def complete(self, prompt: str) -> str: ...


def parse_patch(reply: str) -> Patch:
    """The JSON object in `reply` (code fences / chatter around it tolerated) as a Patch."""
    start, end = reply.find("{"), reply.rfind("}")
    if start < 0 or end < start:
        raise FlakyAnythingError("the model reply has no JSON object", hint=reply[:200])
    try:
        return Patch.model_validate_json(reply[start : end + 1])
    except ValidationError as e:
        raise FlakyAnythingError(f"the model reply is not a valid patch: {e}") from e


Post = Callable[[str, Mapping[str, str], bytes], bytes]


def _urllib_post(
    url: str,
    headers: Mapping[str, str],
    body: bytes,
    sleep: Callable[[float], None] = time.sleep,
) -> bytes:
    """POST; HTTP 429/503 (rate limit, overloaded: common on free tiers) are retried after
    `Retry-After` or RETRY_WAITS."""
    req = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    for wait in (*RETRY_WAITS, None):
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
                data: bytes = resp.read()
                return data
        except urllib.error.HTTPError as e:
            if e.code in RETRY_CODES and wait is not None:
                after = (e.headers.get("Retry-After") or "") if e.headers else ""
                sleep(min(float(after), MAX_WAIT_S) if after.isdigit() else wait)
                continue
            detail = e.read().decode(errors="replace")[:500]
            raise FlakyAnythingError(f"{url}: HTTP {e.code}", hint=detail) from e
        except urllib.error.URLError as e:
            raise FlakyAnythingError(f"{url}: {e.reason}", hint="is the server running?") from e
        except TimeoutError as e:  # the reply stalled mid-read; one more try, not 3x 10 min
            if wait == RETRY_WAITS[0]:
                sleep(wait)
                continue
            raise FlakyAnythingError(
                f"{url}: no reply within {TIMEOUT_S:.0f}s (tried twice)",
                hint="the model server is slow or overloaded; try again later or another model",
            ) from e
    raise AssertionError("unreachable: the last try raises or returns")


class OpenAICompatibleBackend:
    """POST {base_url}/chat/completions; one user message, the reply's text."""

    def __init__(self, model: str, base_url: str, api_key: str | None, post: Post = _urllib_post):
        self.name, self.base_url, self.api_key, self._post = model, base_url, api_key, post

    def complete(self, prompt: str) -> str:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        body = {"model": self.name, "messages": [{"role": "user", "content": prompt}]}
        raw = self._post(
            f"{self.base_url.rstrip('/')}/chat/completions", headers, json.dumps(body).encode()
        )
        try:
            content = json.loads(raw)["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise FlakyAnythingError(
                "unexpected chat-completions reply", hint=raw[:200].decode(errors="replace")
            ) from e
        if not isinstance(content, str):
            raise FlakyAnythingError(
                "the model returned no text", hint=raw[:200].decode(errors="replace")
            )
        return content


class AnthropicBackend:
    """Claude through the official SDK, streamed; refusals fall back server-side."""

    def __init__(self, model: str, client: Any = None):
        if client is None:
            try:
                import anthropic
            except ImportError as e:
                raise FlakyAnythingError(
                    "the anthropic backend needs the [agent] extra",
                    hint="pip install 'flaky-anything[agent]'",
                ) from e
            client = anthropic.Anthropic()  # ANTHROPIC_API_KEY or an `ant auth login` profile
        self.name, self._client = model, client

    def complete(self, prompt: str) -> str:
        with self._client.beta.messages.stream(
            model=self.name,
            max_tokens=MAX_TOKENS,
            output_config={"effort": "high"},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            messages=[{"role": "user", "content": prompt}],
        ) as stream:
            msg = stream.get_final_message()
        if msg.stop_reason in ("refusal", "max_tokens"):
            raise FlakyAnythingError(f"the model stopped early: {msg.stop_reason}")
        return "".join(b.text for b in msg.content if b.type == "text")


def backend_from_env(env: Mapping[str, str] = os.environ) -> Backend:
    spec = env.get(MODEL_ENV, "")
    provider, _, model = spec.partition("/")
    if provider not in PROVIDERS or not model:
        raise FlakyAnythingError(
            f"{MODEL_ENV}={spec!r}: expected <provider>/<model>",
            hint=f"providers: {', '.join(PROVIDERS)}; e.g. anthropic/claude-opus-5-5, "
            "ollama/llama3.1. Or use `fix --emit-prompt` with any agent, no key needed.",
        )
    if provider == "anthropic":
        return AnthropicBackend(model)
    base_url, key_env = OPENAI_COMPATIBLE[provider]
    base_url = env.get(BASE_URL_ENV) or base_url
    if not base_url:
        raise FlakyAnythingError(f"provider 'custom' needs {BASE_URL_ENV}")
    key = env.get(API_KEY_ENV) or (env.get(key_env) if key_env else None)
    if key_env and not key:
        raise FlakyAnythingError(f"{provider} needs an API key", hint=f"set {key_env}")
    return OpenAICompatibleBackend(model, base_url, key)
