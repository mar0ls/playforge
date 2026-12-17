"""What it takes to talk to "OpenAI-compatible" servers (vLLM, LiteLLM, LocalAI, …).

They share the URL shape and little else: some need no API key, some reject a
`system` message or `response_format`, a small context window refuses the
requested `max_tokens`, and reasoning models return their thinking next to — or
instead of — the answer. Everything here is pure, so it is tested without a server.
"""
from __future__ import annotations

import json
import re
from typing import Iterable, Iterator
from urllib.parse import urlsplit

import anthropic
import httpx

OPENAI_DEFAULT_BASE_URL = "https://api.openai.com/v1"


class ProviderError(RuntimeError):
    """The model server answered, but not with anything usable."""


def normalize_base_url(url: str) -> str:
    """Accept what people actually paste: a bare host, or the full endpoint."""
    url = (url or "").strip().rstrip("/")
    if not url:
        return OPENAI_DEFAULT_BASE_URL
    url = url.removesuffix("/chat/completions")
    if not urlsplit(url).path:
        url += "/v1"
    return url


def auth_headers(api_key: str) -> dict[str, str]:
    # vLLM without --api-key wants no header at all, and "Bearer " is not a legal one.
    return {"Authorization": f"Bearer {api_key}"} if api_key else {}


def _merge_into_user_turns(messages: list[dict]) -> list[dict]:
    """Fold `system` into the first user turn and make user/assistant alternate,
    for chat templates (Gemma, older Mistral) that insist on exactly that."""
    system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
    merged: list[dict] = []
    for m in messages:
        if m["role"] == "system" or (not merged and m["role"] == "assistant"):
            continue
        if merged and merged[-1]["role"] == m["role"]:
            merged[-1]["content"] += "\n\n" + m["content"]
        else:
            merged.append(dict(m))
    if system:
        if merged:
            merged[0]["content"] = f"{system}\n\n{merged[0]['content']}"
        else:
            merged = [{"role": "user", "content": system}]
    return merged


def adapt_request(body: dict, error_text: str) -> dict | None:
    """Return a request the server should accept, given why it rejected `body`.

    None when the rejection isn't about something we can change. Each adaptation
    removes its own trigger, so repeated calls can't loop.
    """
    text = error_text.lower()
    messages = body.get("messages") or []

    if "max_tokens" in body and "max_completion_tokens" in text and "unsupported" in text:
        out = dict(body)
        out["max_completion_tokens"] = out.pop("max_tokens")
        return out
    for limit in ("max_tokens", "max_completion_tokens"):
        # Without a limit the server uses whatever room the context window has left.
        if limit in body and ("max_tokens" in text or "maximum context length" in text):
            return {k: v for k, v in body.items() if k != limit}
    if "temperature" in body and "temperature" in text:
        return {k: v for k, v in body.items() if k != "temperature"}
    if "response_format" in body and ("response_format" in text or "guided" in text):
        return {k: v for k, v in body.items() if k != "response_format"}
    if (any(m["role"] == "system" for m in messages)
            and ("system" in text or "roles must alternate" in text)):
        return {**body, "messages": _merge_into_user_turns(messages)}
    return None


_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)


def strip_reasoning(text: str) -> str:
    """Remove inline chain-of-thought left in `content` when the server has no
    reasoning parser. Templates that open the tag in the prompt leave only the
    closing one behind."""
    text = _THINK_BLOCK_RE.sub("", text or "")
    if "</think>" in text:
        text = text.rsplit("</think>", 1)[1]
    elif text.lstrip().startswith("<think>"):
        text = ""  # cut off mid-thought: there is no answer in here
    return text.strip()


def hide_thinking(deltas: Iterable[str]) -> Iterator[str]:
    """Stream filter: hold back a leading <think>…</think> block.

    Servers without a reasoning parser send the chain of thought as ordinary
    content, and it would otherwise scroll past on the user's screen.
    """
    opening, closing = "<think>", "</think>"
    buffer, state = "", "start"           # start -> thinking -> answering
    for delta in deltas:
        if state == "answering":
            yield delta
            continue
        buffer += delta
        if state == "start":
            head = buffer.lstrip()
            if head.startswith(opening):
                state = "thinking"
            elif not opening.startswith(head):
                state = "answering"
                yield buffer
                continue
        if state == "thinking" and closing in buffer:
            state = "answering"
            rest = buffer.split(closing, 1)[1].lstrip()
            if rest:
                yield rest
    if state == "start" and buffer:
        yield buffer
    elif state == "thinking":
        raise empty_reply_error("length")


def empty_reply_error(finish_reason: str | None) -> ProviderError:
    if finish_reason == "length":
        return ProviderError(
            "The model used its whole token budget before answering. This is typical of "
            "reasoning models: disable thinking on the server, or use a model with a "
            "larger context window.")
    return ProviderError("The model returned an empty reply.")


def reply_text(data: dict) -> str:
    """The answer in a chat-completion response, or a ProviderError saying why not."""
    choices = data.get("choices") if isinstance(data, dict) else None
    if not choices:
        raise ProviderError(f"Unexpected response from the model server: {json.dumps(data)[:200]}")
    content = (choices[0].get("message") or {}).get("content")
    text = strip_reasoning(content) if isinstance(content, str) else ""
    if not text:
        raise empty_reply_error(choices[0].get("finish_reason"))
    return text


def server_message(response: httpx.Response) -> str:
    """The server's own explanation; the status line alone rarely says anything."""
    try:
        raw = response.text
    except httpx.ResponseNotRead:
        return ""
    try:
        data = json.loads(raw)
        err = data.get("error", data)
        if isinstance(err, str):
            return err[:500]
        msg = err.get("message") or err.get("detail")
        if msg:
            return str(msg)[:500]
    except (ValueError, AttributeError):
        pass
    return raw.strip()[:300]


def describe_error(exc: Exception) -> tuple[int, str]:
    """(HTTP status for our API, message for the user) for a failed model call.

    502 marks "the model server is the problem", so it isn't mistaken for a bug
    in this application.
    """
    if isinstance(exc, ProviderError):
        return 502, str(exc)
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        msg = f"The model server answered {code}"
        detail = server_message(exc.response).rstrip(". ")
        msg += f": {detail}." if detail else "."
        if code in (401, 403):
            msg += " Check the API key in Settings."
        elif code == 404:
            msg += " Check the base URL and model name in Settings."
        return 502, msg
    if isinstance(exc, httpx.TimeoutException):
        return 502, "The model server did not answer in time. Raise the timeout in Settings."
    if isinstance(exc, httpx.TransportError):
        try:
            url = str(exc.request.url)
        except RuntimeError:
            url = "the configured URL"
        msg = f"Cannot reach the model server at {url} ({exc})."
        if "localhost" in url or "127.0.0.1" in url:
            msg += (" Inside Docker, localhost is the container itself — use "
                    "host.docker.internal to reach a server on the host.")
        return 502, msg
    if isinstance(exc, anthropic.APIError):
        return 502, f"Anthropic API error: {exc}"
    return 500, str(exc) or type(exc).__name__
