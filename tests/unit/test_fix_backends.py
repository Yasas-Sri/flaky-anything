"""Backends with fake transports/clients: no network, no keys."""

import email.message
import io
import json
import urllib.error
import urllib.request
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any

import pytest

from flaky_anything.errors import FlakyAnythingError
from flaky_anything.fix.backends import (
    MAX_WAIT_S,
    RETRY_WAITS,
    AnthropicBackend,
    OpenAICompatibleBackend,
    _urllib_post,
    backend_from_env,
    parse_patch,
)

PATCH = {
    "files": [{"path": "tests/test_a.py", "new_content": "x = 1\n"}],
    "explanation": "order: the polluter now cleans up.",
    "touches_production_code": False,
}


def test_parse_patch_tolerates_fences_and_chatter() -> None:
    p = parse_patch(f"Here you go:\n```json\n{json.dumps(PATCH)}\n```\nDone.")
    assert p.files[0].path == "tests/test_a.py"
    assert not p.touches_production_code


@pytest.mark.parametrize("bad", ["no json here", '{"files": []}', "{not json}"])
def test_parse_patch_rejects_non_patches(bad: str) -> None:
    with pytest.raises(FlakyAnythingError):
        parse_patch(bad)


@pytest.mark.parametrize("path", ["/etc/passwd", "../outside.py", "a/../../b.py", "", "a\\b.py"])
def test_patch_paths_must_stay_inside_the_project(path: str) -> None:
    with pytest.raises(FlakyAnythingError):
        parse_patch(json.dumps({**PATCH, "files": [{"path": path, "new_content": ""}]}))


def test_openai_compatible_request_and_reply() -> None:
    sent: list[tuple[str, Mapping[str, str], dict[str, Any]]] = []

    def post(url: str, headers: Mapping[str, str], body: bytes) -> bytes:
        sent.append((url, headers, json.loads(body)))
        return json.dumps({"choices": [{"message": {"content": "hi"}}]}).encode()

    b = OpenAICompatibleBackend("llama3.1", "http://localhost:11434/v1/", None, post)
    assert b.complete("prompt") == "hi"
    url, headers, body = sent[0]
    assert url == "http://localhost:11434/v1/chat/completions"
    assert "Authorization" not in headers
    assert body == {"model": "llama3.1", "messages": [{"role": "user", "content": "prompt"}]}

    keyed = OpenAICompatibleBackend("gpt-5", "https://x/v1", "sk-1", post)
    keyed.complete("p")
    assert sent[1][1]["Authorization"] == "Bearer sk-1"


def test_openai_compatible_bad_reply() -> None:
    b = OpenAICompatibleBackend("m", "http://x", None, lambda *a: b'{"error": "nope"}')
    with pytest.raises(FlakyAnythingError, match="unexpected"):
        b.complete("p")


class FakeStream:
    def __init__(self, msg: Any, seen: dict[str, Any], **kw: Any) -> None:
        self.msg = msg
        seen.update(kw)

    def __enter__(self) -> "FakeStream":
        return self

    def __exit__(self, *exc: object) -> None:
        pass

    def get_final_message(self) -> Any:
        return self.msg


def fake_client(stop_reason: str, seen: dict[str, Any]) -> Any:
    msg = SimpleNamespace(
        stop_reason=stop_reason,
        content=[
            SimpleNamespace(type="thinking", thinking=""),
            SimpleNamespace(type="text", text="{...}"),
        ],
    )
    stream = lambda **kw: FakeStream(msg, seen, **kw)  # noqa: E731
    return SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(stream=stream)))


def test_anthropic_backend_streams_text_only() -> None:
    seen: dict[str, Any] = {}
    b = AnthropicBackend("claude-opus-5-5", client=fake_client("end_turn", seen))
    assert b.complete("prompt") == "{...}"
    assert seen["model"] == "claude-opus-5-5"
    assert seen["fallbacks"] == "default"
    assert seen["messages"] == [{"role": "user", "content": "prompt"}]


@pytest.mark.parametrize("reason", ["refusal", "max_tokens"])
def test_anthropic_backend_early_stop_is_an_error(reason: str) -> None:
    b = AnthropicBackend("claude-opus-5-5", client=fake_client(reason, {}))
    with pytest.raises(FlakyAnythingError, match=reason):
        b.complete("p")


@pytest.mark.parametrize(
    ("env", "base_url", "key"),
    [
        ({"FLAKY_ANYTHING_MODEL": "ollama/llama3.1"}, "http://localhost:11434/v1", None),
        (
            {"FLAKY_ANYTHING_MODEL": "gemini/gemini-2.5-pro", "GEMINI_API_KEY": "g"},
            "https://generativelanguage.googleapis.com/v1beta/openai",
            "g",
        ),
        (
            {"FLAKY_ANYTHING_MODEL": "openai/gpt-5", "OPENAI_API_KEY": "o"},
            "https://api.openai.com/v1",
            "o",
        ),
        (
            {
                "FLAKY_ANYTHING_MODEL": "custom/qwen",
                "FLAKY_ANYTHING_BASE_URL": "http://box:8000/v1",
                "FLAKY_ANYTHING_API_KEY": "c",
            },
            "http://box:8000/v1",
            "c",
        ),
    ],
)
def test_backend_from_env_openai_compatible(
    env: dict[str, str], base_url: str, key: str | None
) -> None:
    b = backend_from_env(env)
    assert isinstance(b, OpenAICompatibleBackend)
    assert (b.base_url, b.api_key) == (base_url, key)
    assert b.name == env["FLAKY_ANYTHING_MODEL"].split("/", 1)[1]


def test_backend_from_env_anthropic(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")  # client construction only; no request
    b = backend_from_env({"FLAKY_ANYTHING_MODEL": "anthropic/claude-opus-5-5"})
    assert isinstance(b, AnthropicBackend)
    assert b.name == "claude-opus-5-5"


@pytest.mark.parametrize(
    ("env", "match"),
    [
        ({}, "expected <provider>/<model>"),
        ({"FLAKY_ANYTHING_MODEL": "nope/x"}, "expected"),
        ({"FLAKY_ANYTHING_MODEL": "openai/"}, "expected"),
        ({"FLAKY_ANYTHING_MODEL": "openai/gpt-5"}, "needs an API key"),
        ({"FLAKY_ANYTHING_MODEL": "custom/x"}, "FLAKY_ANYTHING_BASE_URL"),
    ],
)
def test_backend_from_env_errors(env: dict[str, str], match: str) -> None:
    with pytest.raises(FlakyAnythingError, match=match):
        backend_from_env(env)


def _http_error(code: int, retry_after: str | None = None) -> urllib.error.HTTPError:
    hdrs = email.message.Message()
    if retry_after is not None:
        hdrs["Retry-After"] = retry_after
    return urllib.error.HTTPError("u", code, "x", hdrs, io.BytesIO(b"busy"))


class _Resp(io.BytesIO):
    def __enter__(self) -> "_Resp":
        return self

    def __exit__(self, *a: object) -> None:
        pass


def test_overloaded_and_rate_limited_are_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    errors = [_http_error(503), _http_error(429, retry_after="7"), _http_error(503, "9999")]

    def urlopen(req: object, timeout: float) -> _Resp:
        if errors:
            raise errors.pop(0)
        return _Resp(b"ok")

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    waits: list[float] = []
    assert _urllib_post("http://x.invalid", {}, b"", sleep=waits.append) == b"ok"
    assert waits == [RETRY_WAITS[0], 7.0, MAX_WAIT_S]  # default, Retry-After, capped


def test_retries_give_up_and_other_errors_fail_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def urlopen(req: object, timeout: float) -> _Resp:
        calls.append(1)
        raise _http_error(503 if len(calls) < 9 else 400)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    with pytest.raises(FlakyAnythingError, match="HTTP 503"):
        _urllib_post("http://x.invalid", {}, b"", sleep=lambda s: None)
    assert len(calls) == len(RETRY_WAITS) + 1
    calls[:] = [0] * 8  # next call is the 9th: HTTP 400, never retried
    with pytest.raises(FlakyAnythingError, match="HTTP 400"):
        _urllib_post("http://x.invalid", {}, b"", sleep=lambda s: None)
    assert len(calls) == 9


def test_a_stalled_reply_is_retried_once_then_explained(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def urlopen(req: object, timeout: float) -> _Resp:
        calls.append(1)
        raise TimeoutError("The read operation timed out")

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    with pytest.raises(FlakyAnythingError, match="no reply within"):
        _urllib_post("http://x.invalid", {}, b"", sleep=lambda s: None)
    assert len(calls) == 2
