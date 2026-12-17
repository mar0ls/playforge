"""OpenAI-compatible servers (vLLM & co.): what they reject and what they return.

The HTTP layer is a stubbed httpx transport, so the real request building,
adaptation and response parsing run.
"""
from __future__ import annotations

import json

import httpx
import pytest

from app.core import ai
from app.core.ai import openai_compat as compat
from app.core.ai import providers
from app.core.ai.generate import _parse_spec

CFG = {"model": "Qwen/Qwen3-8B", "base_url": "http://vllm:8000/v1", "api_key": "", "timeout": 5}
MESSAGES = [{"role": "system", "content": "be brief"}, {"role": "user", "content": "hi"}]


def _serve(monkeypatch, handler):
    """Route providers' httpx traffic to `handler(body) -> (status, payload)`."""
    seen: list[tuple[httpx.Request, dict]] = []

    def transport(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        seen.append((request, body))
        status, payload = handler(body)
        if isinstance(payload, str):
            return httpx.Response(status, content=payload.encode())
        return httpx.Response(status, json=payload)

    real = httpx.Client
    monkeypatch.setattr(providers.httpx, "Client",
                        lambda *a, **kw: real(*a, **{**kw, "transport": httpx.MockTransport(transport)}))
    return seen


def _reply(content, finish="stop"):
    return {"choices": [{"message": {"content": content}, "finish_reason": finish}]}


def _sse(*chunks):
    return "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"


def _delta(content, finish=None):
    return {"choices": [{"delta": {"content": content}, "finish_reason": finish}]}


# --- configuration ----------------------------------------------------------

@pytest.mark.parametrize("given,expected", [
    ("", compat.OPENAI_DEFAULT_BASE_URL),
    ("http://vllm:8000", "http://vllm:8000/v1"),
    ("http://vllm:8000/", "http://vllm:8000/v1"),
    ("http://vllm:8000/v1/", "http://vllm:8000/v1"),
    ("http://vllm:8000/v1/chat/completions", "http://vllm:8000/v1"),
    ("https://gw.local/llm/v1", "https://gw.local/llm/v1"),
])
def test_base_url_is_normalised(given, expected):
    assert compat.normalize_base_url(given) == expected


@pytest.mark.parametrize("chosen", ["openai", "auto"])
async def test_self_hosted_endpoint_needs_no_key(monkeypatch, chosen):
    values = {"ai.provider": chosen, "ai.openai_base_url": "http://vllm:8000", "ai.openai_model": "m"}

    async def setting(key):
        return values.get(key, "")

    monkeypatch.setattr(ai, "setting", setting)
    provider, cfg = await ai.resolve_provider()
    assert provider == "openai"
    assert cfg["base_url"] == "http://vllm:8000/v1"
    assert cfg["api_key"] == ""


def test_no_authorization_header_without_a_key(monkeypatch):
    seen = _serve(monkeypatch, lambda body: (200, _reply("ok")))
    providers._openai_chat(MESSAGES, CFG)
    assert "authorization" not in seen[0][0].headers
    providers._openai_chat(MESSAGES, {**CFG, "api_key": "s3cret"})
    assert seen[1][0].headers["authorization"] == "Bearer s3cret"


# --- adapting a rejected request --------------------------------------------

def test_system_role_is_folded_into_the_first_user_turn(monkeypatch):
    def handler(body):
        if body["messages"][0]["role"] == "system":
            return 400, {"object": "error", "message": "System role not supported"}
        return 200, _reply("ok")

    seen = _serve(monkeypatch, handler)
    assert providers._provider_chat("openai", "be brief", [{"role": "user", "content": "hi"}], CFG) == "ok"
    assert seen[-1][1]["messages"] == [{"role": "user", "content": "be brief\n\nhi"}]


def test_merging_makes_turns_alternate():
    out = compat._merge_into_user_turns([
        {"role": "system", "content": "S"}, {"role": "assistant", "content": "orphan"},
        {"role": "user", "content": "a"}, {"role": "user", "content": "b"},
        {"role": "assistant", "content": "c"},
    ])
    assert [m["role"] for m in out] == ["user", "assistant"]
    assert out[0]["content"] == "S\n\na\n\nb"


@pytest.mark.parametrize("error,gone,added", [
    ("'max_tokens' is too large: 2000", "max_tokens", None),
    ("This model's maximum context length is 4096 tokens", "max_tokens", None),
    ("Unsupported parameter: 'max_tokens'. Use 'max_completion_tokens' instead.",
     "max_tokens", "max_completion_tokens"),
    ("Unsupported value: 'temperature'", "temperature", None),
    ("response_format type json_object is not supported", "response_format", None),
])
def test_adapt_request(error, gone, added):
    body = {"messages": MESSAGES, "max_tokens": 10, "temperature": 0.3,
            "response_format": {"type": "json_object"}}
    out = compat.adapt_request(body, error)
    assert gone not in out
    assert added is None or out[added] == 10


def test_unrelated_rejection_is_reported_not_retried(monkeypatch):
    seen = _serve(monkeypatch, lambda body: (400, {"message": "bad things"}))
    with pytest.raises(httpx.HTTPStatusError):
        providers._openai_chat(MESSAGES, CFG)
    assert len(seen) == 1


def test_a_server_that_keeps_refusing_does_not_loop(monkeypatch):
    seen = _serve(monkeypatch, lambda body: (400, {"message": "max_tokens temperature system"}))
    with pytest.raises(httpx.HTTPStatusError):
        providers._openai_chat(MESSAGES, CFG)
    with pytest.raises(httpx.HTTPStatusError):
        list(providers._openai_chat_stream(CFG, MESSAGES))
    assert len(seen) <= 2 * (providers._MAX_ADAPTATIONS + 1)


# --- reading the reply ------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("<think>hmm</think>\nanswer", "answer"),
    ("hmm, the template opened the tag</think>answer", "answer"),
    ("<think>cut off mid-thought", ""),
    ("plain", "plain"),
])
def test_strip_reasoning(raw, expected):
    assert compat.strip_reasoning(raw) == expected


@pytest.mark.parametrize("payload,match", [
    (_reply(None, "length"), "token budget"),
    (_reply("", "stop"), "empty reply"),
    ({"object": "error"}, "Unexpected response"),
])
def test_unusable_reply_says_why(payload, match):
    with pytest.raises(ai.ProviderError, match=match):
        compat.reply_text(payload)


def test_reasoning_model_gets_the_whole_window_on_the_second_try(monkeypatch):
    seen = _serve(monkeypatch, lambda body: (200, _reply(None, "length") if "max_tokens" in body
                                             else _reply("done")))
    assert providers._provider_text("openai", "s", "u", CFG) == "done"
    assert "max_tokens" not in seen[-1][1]


def test_json_wrapped_in_prose_and_thinking_is_parsed():
    assert _parse_spec('<think>{"no": 1}</think>Here you go: {"name": "x"} Enjoy!') == {"name": "x"}


# --- streaming --------------------------------------------------------------

def test_stream_ignores_chunks_without_choices(monkeypatch):
    _serve(monkeypatch, lambda body: (200, _sse(_delta("he"), {"choices": [], "usage": {}}, _delta("y", "stop"))))
    assert list(providers._openai_chat_stream(CFG, MESSAGES)) == ["he", "y"]


def test_stream_adapts_to_a_rejection(monkeypatch):
    def handler(body):
        if "max_tokens" in body:
            return 400, {"error": {"message": "max_tokens is too large"}}
        return 200, _sse(_delta("ok", "stop"))

    _serve(monkeypatch, handler)
    assert list(providers._openai_chat_stream(CFG, MESSAGES)) == ["ok"]


def test_stream_with_only_reasoning_retries_then_explains(monkeypatch):
    seen = _serve(monkeypatch, lambda body: (200, _sse(_delta(None, "length"))))
    with pytest.raises(ai.ProviderError, match="token budget"):
        list(providers._openai_chat_stream(CFG, MESSAGES))
    assert len(seen) == 2


def test_stream_surfaces_an_error_chunk(monkeypatch):
    _serve(monkeypatch, lambda body: (200, _sse({"error": {"message": "engine died"}})))
    with pytest.raises(ai.ProviderError, match="engine died"):
        list(providers._openai_chat_stream(CFG, MESSAGES))


# --- what the user is told --------------------------------------------------

def _status_error(code, payload):
    request = httpx.Request("POST", "http://vllm:8000/v1/chat/completions")
    return httpx.HTTPStatusError("x", request=request,
                                 response=httpx.Response(code, json=payload, request=request))


@pytest.mark.parametrize("payload", [
    {"message": "no such model"}, {"error": {"message": "no such model"}},
    {"error": "no such model"}, {"detail": "no such model"},
])
def test_server_explanation_reaches_the_user(payload):
    status, message = ai.describe_error(_status_error(404, payload))
    assert status == 502
    assert "no such model" in message and "model name" in message


def test_connection_failure_on_localhost_mentions_docker():
    request = httpx.Request("POST", "http://localhost:8000/v1/chat/completions")
    status, message = ai.describe_error(httpx.ConnectError("refused", request=request))
    assert status == 502 and "host.docker.internal" in message


def test_our_own_bug_is_still_a_500():
    assert ai.describe_error(KeyError("x"))[0] == 500


async def test_chat_endpoint_answers_502_with_the_reason(monkeypatch):
    from fastapi import HTTPException

    from app.api.ai import ChatIn, chat

    async def enabled():
        return True

    async def boom(*a, **kw):
        raise ai.ProviderError("The model returned an empty reply.")

    monkeypatch.setattr(ai, "ai_enabled", enabled)
    monkeypatch.setattr(ai, "chat", boom)
    with pytest.raises(HTTPException) as exc:
        await chat(ChatIn(messages=[{"role": "user", "content": "x"}]))
    assert exc.value.status_code == 502
    assert exc.value.detail == "Chat failed: The model returned an empty reply."


async def test_probe_without_a_key_for_a_self_hosted_server(monkeypatch):
    pytest.importorskip("aiosqlite")
    from app.api.ai import ProbeIn, probe
    from app.core import settings_store
    from app.models.db import init_db

    await init_db()
    await settings_store.set("ai.openai_key", "")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    seen = _serve(monkeypatch, lambda body: (200, {"data": [{"id": "Qwen/Qwen3-8B"}]}))
    out = await probe(ProbeIn(provider="openai", base_url="http://vllm:8000"))
    assert out["models"][0]["id"] == "Qwen/Qwen3-8B"
    assert str(seen[0][0].url) == "http://vllm:8000/v1/models"


def test_a_truncated_answer_is_asked_for_again(monkeypatch):
    seen = _serve(monkeypatch, lambda body: (200, _reply("However", "length") if "max_tokens" in body
                                             else _reply("However, nothing is risky.")))
    assert providers._provider_text("openai", "s", "u", CFG) == "However, nothing is risky."
    assert len(seen) == 2


def test_ollama_gets_a_larger_budget_after_a_truncated_answer(monkeypatch):
    def handler(body):
        cut = body["options"]["num_predict"] == 100
        return 200, {"message": {"content": "Howe" if cut else "However, done."},
                     "done_reason": "length" if cut else "stop"}

    seen = _serve(monkeypatch, handler)
    out = providers._ollama_chat({"url": "http://o:11434", "model": "m", "timeout": 5},
                                 [{"role": "user", "content": "x"}], num_predict=100)
    assert out["message"]["content"] == "However, done."
    assert [b["options"]["num_predict"] for _, b in seen] == [100, 400]


def test_bad_json_from_the_model_is_a_502_not_our_bug():
    with pytest.raises(ai.ProviderError) as exc:
        _parse_spec('{"a" 1}')
    assert ai.describe_error(exc.value)[0] == 502


async def test_suggest_fix_samples_again_after_bad_json(monkeypatch):
    calls = []

    def provider_json(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise ai.ProviderError("bad json")
        return {"root_cause": "typo"}

    async def resolve():
        return "ollama", {"model": "m"}

    monkeypatch.setattr(ai, "resolve_provider", resolve)
    monkeypatch.setattr(ai, "_provider_json", provider_json)
    monkeypatch.setattr(ai, "validate_text", lambda t: {})
    assert (await ai.suggest_fix({}))["root_cause"] == "typo"
    assert len(calls) == 2


@pytest.mark.parametrize("deltas,shown", [
    (["<th", "ink>\nOkay, the user", " wants</thi", "nk>\n\nUse copy."], "Use copy."),
    (["<think></think>", "Use ", "copy."], "Use copy."),
    (["Use ", "copy."], "Use copy."),
    (["<", "html> is not thinking"], "<html> is not thinking"),
    (["<"], "<"),
])
def test_streamed_thinking_is_never_shown(deltas, shown):
    assert "".join(compat.hide_thinking(iter(deltas))) == shown


def test_stream_that_is_all_thinking_says_why():
    with pytest.raises(ai.ProviderError, match="token budget"):
        list(compat.hide_thinking(iter(["<think>", "still going"])))


def test_status_message_reads_as_a_sentence():
    _, message = ai.describe_error(_status_error(401, {"error": "Unauthorized"}))
    assert "401: Unauthorized. Check" in message
