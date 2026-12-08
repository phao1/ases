"""Shape profiled chat requests and inspect OpenAI-compatible response bodies."""

import json
import re
from collections.abc import Iterator, Mapping

from ases import tokens
from ases.models import ModelProfile

REPLY_TRUNCATED_HINT = "reply was cut off before any answer; raise max_output or disable thinking"
BUDGET_EXHAUSTED_MESSAGE = "ASES budget exhausted"
_THINK_OPEN = re.compile(r"\s*<think>", re.IGNORECASE)
_THINK_CLOSE = re.compile(r"</think>", re.IGNORECASE)
_OUTPUT_FIELDS = ("max_tokens", "max_completion_tokens")


def strip_thinking(text: str) -> str:
    opening = _THINK_OPEN.match(text)
    if opening is None:
        return text
    closing = _THINK_CLOSE.search(text, opening.end())
    return text[closing.end():].lstrip() if closing else ""


def json_object(body: bytes) -> dict:
    try:
        value = json.loads(body)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def encode_request(request: dict) -> bytes:
    return json.dumps(request, ensure_ascii=False).encode("utf-8", errors="backslashreplace")


def estimate_prompt(request: Mapping) -> int:
    messages = {field: request[field] for field in ("messages", "tools") if field in request}
    return tokens.estimate(json.dumps(messages, ensure_ascii=False, separators=(",", ":")))


def profile_request(request: dict, profile: ModelProfile, window: int, *, job: bool) -> tuple[dict, int]:
    """Return the upstream request and the estimate used to reserve room for output."""
    shaped = {**profile.extra_body, **request, "model": profile.model}
    if profile.stream_only:
        shaped["stream"] = True
    if shaped.get("stream") is True:
        options = shaped.get("stream_options")
        shaped["stream_options"] = {**(options if isinstance(options, dict) else {}), "include_usage": True}
    if job:
        shaped.pop("n", None)
    for field in profile.drop_params:
        shaped.pop(field, None)
    prompt = estimate_prompt(shaped)

    other = _OUTPUT_FIELDS[1] if profile.token_param == _OUTPUT_FIELDS[0] else _OUTPUT_FIELDS[0]
    output = request.get(profile.token_param, request.get(other, shaped.get(profile.token_param, shaped.get(other))))
    if type(output) is not int or output < 1:
        output = profile.max_output or (4096 if job else 0)
    for field in _OUTPUT_FIELDS:
        shaped.pop(field, None)
    if (output or profile.min_output) and profile.token_param not in profile.drop_params:
        shaped[profile.token_param] = max(1, profile.output_limit(output, window - prompt))
    return shaped, prompt


def sse_objects(body: bytes) -> Iterator[dict]:
    for line in body.splitlines():
        line = line.lstrip()
        if line.startswith(b"data:") and (value := json_object(line[5:].strip())):
            yield value


def response_objects(body: bytes) -> Iterator[dict]:
    value = json_object(body)
    if value:
        yield value
    else:
        yield from sse_objects(body)


def response_usage(body: bytes) -> dict:
    last = {}
    metered = {}
    for value in response_objects(body):
        if isinstance(usage := value.get("usage"), dict):
            last = usage
            if usable_usage(usage):
                metered = usage
    return metered or last


def _append_delta(target: dict, delta: dict, fields: tuple[str, ...]) -> None:
    for name in fields:
        if isinstance(value := delta.get(name), str):
            target[name] = target.get(name, "") + value


def completion_from_sse(body: bytes, usage: dict) -> dict:
    """Reassemble a buffered OpenAI-compatible stream for a non-streaming caller."""
    metadata = {}
    choices: dict[int, dict] = {}
    calls: dict[int, dict[int, dict]] = {}
    for event in sse_objects(body):
        if event.get("error"):
            return {}
        for name in ("id", "created", "model", "system_fingerprint", "service_tier"):
            if name in event:
                metadata[name] = event[name]
        if not isinstance(items := event.get("choices"), list):
            continue
        for item in items:
            if not isinstance(item, dict) or type(index := item.get("index", 0)) is not int:
                continue
            choice = choices.setdefault(index, {"index": index, "message": {"role": "assistant"},
                                                "finish_reason": None})
            if isinstance(reason := item.get("finish_reason"), str):
                choice["finish_reason"] = reason
            if not isinstance(delta := item.get("delta"), dict):
                continue
            message = choice["message"]
            if isinstance(role := delta.get("role"), str):
                message["role"] = role
            _append_delta(message, delta, ("content", "reasoning_content", "refusal"))
            if isinstance(legacy := delta.get("function_call"), dict):
                _append_delta(message.setdefault("function_call", {}), legacy, ("name", "arguments"))
            if not isinstance(tool_calls := delta.get("tool_calls"), list):
                continue
            for position, fragment in enumerate(tool_calls):
                if not isinstance(fragment, dict) or type(tool := fragment.get("index", position)) is not int:
                    continue
                call = calls.setdefault(index, {}).setdefault(tool, {})
                for key in ("id", "type"):
                    if isinstance(value := fragment.get(key), str):
                        call[key] = value
                if isinstance(function := fragment.get("function"), dict):
                    _append_delta(call.setdefault("function", {}), function, ("name", "arguments"))
    for index, choice in choices.items():
        message = choice["message"]
        message.setdefault("content", None)
        if index in calls:
            message["tool_calls"] = [call for _, call in sorted(calls[index].items())]
    if not choices:
        return {}
    return {**metadata, "object": "chat.completion", "choices": [choice for _, choice in sorted(choices.items())],
            **({"usage": usage} if usage else {})}


def token_count(usage: dict, field: str, default: int = 0) -> int:
    value = usage.get(field)
    return value if type(value) is int and value >= 0 else default


def usable_usage(usage: dict) -> bool:
    return all(token_count(usage, field, -1) >= 0 for field in ("prompt_tokens", "completion_tokens"))


def _choices(response: bytes) -> Iterator[tuple[dict, dict]]:
    for item in response_objects(response):
        if isinstance(choices := item.get("choices"), list):
            for choice in choices:
                if isinstance(choice, dict):
                    message = choice.get("delta", choice.get("message"))
                    yield choice, message if isinstance(message, dict) else {}


def estimate_completion(response: bytes) -> int:
    parts = []
    for _, message in _choices(response):
        for name in ("content", "reasoning_content"):
            if isinstance(value := message.get(name), str):
                parts.append(value)
        if isinstance(calls := message.get("tool_calls"), list):
            for call in calls:
                function = call.get("function") if isinstance(call, dict) else None
                if isinstance(function, dict):
                    parts.extend(value for value in (function.get("name"), function.get("arguments"))
                                 if isinstance(value, str))
    return tokens.estimate("".join(parts))


def reply_truncated(response: bytes) -> bool:
    parts = []
    cut_off = False
    for choice, message in _choices(response):
        if choice.get("index", 0) != 0:
            continue
        cut_off |= choice.get("finish_reason") == "length"
        if isinstance(value := message.get("content"), str):
            parts.append(value)
    return cut_off and not strip_thinking("".join(parts)).strip()


def context_error(status: int, body: bytes) -> bool:
    if status not in (400, 413):
        return False
    text = body.lower()
    return (any(hint in text for hint in (b"context_length_exceeded", b"maximum context length",
                                         b"context window", b"too long"))
            or b"exceeds" in text and b"token" in text)


def budget_error(status: int, body: bytes) -> bool:
    if status != 429:
        return False
    error = json_object(body).get("error")
    return (isinstance(error, dict) and error.get("code") == "budget_exhausted"
            and error.get("message") == BUDGET_EXHAUSTED_MESSAGE)
