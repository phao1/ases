"""Use the attempt's injected HTTP proxy, certificate authorities and model endpoint."""

import json
import os
import re
import ssl
import sys
from pathlib import Path
from threading import Lock
from urllib.error import HTTPError
from urllib.request import HTTPSHandler, Request, build_opener

from ases.eval_platform import KeepEndpoint
from ases.gateway.chat import BUDGET_EXHAUSTED_MESSAGE, context_error, encode_request, json_object, token_count
from ases.gateway.proxy import Upstream
from ases.models import ModelProfile


def _messages_request(request: dict) -> dict:
    """Translate the metering gateway's non-streaming chat format to Anthropic Messages."""
    data = {field: request[field] for field in ("model", "max_tokens", "temperature") if field in request}
    messages, system = [], []
    for message in request["messages"]:
        role, content = message["role"], message.get("content")
        if role == "system":
            system.append(content)
        elif role == "tool":
            messages.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": message["tool_call_id"],
                                                          "content": content}]})
        elif calls := message.get("tool_calls"):
            blocks = [{"type": "text", "text": content}] if content else []
            for call in calls:
                function = call["function"]
                blocks.append({"type": "tool_use", "id": call["id"], "name": function["name"],
                               "input": json.loads(function["arguments"])})
            messages.append({"role": role, "content": blocks})
        else:
            messages.append({"role": role, "content": content})
    if tools := request.get("tools"):
        data["tools"] = [{"name": fn["name"], "description": fn["description"], "input_schema": fn["parameters"]}
                         for fn in (tool["function"] for tool in tools)]
        data["tool_choice"] = {"type": "auto", "disable_parallel_tool_use": True}
    return {**data, "system": "\n\n".join(system), "messages": messages}


def _chat_response(response: dict) -> dict:
    if not isinstance(content := response.get("content"), list):
        return {}
    blocks = [block for block in content if isinstance(block, dict)]
    text = "".join(block["text"] for block in blocks if block.get("type") == "text"
                   and isinstance(block.get("text"), str))
    calls = [{"type": "function", "id": block.get("id"), "function": {"name": block.get("name"),
              "arguments": json.dumps(block.get("input"), ensure_ascii=False)}}
             for block in blocks if block.get("type") == "tool_use"]
    message = {"role": "assistant", "content": text, **({"tool_calls": calls} if calls else {})}
    reason = {"max_tokens": "length", "tool_use": "tool_calls"}.get(response.get("stop_reason"), "stop")
    result = {"choices": [{"message": message, "finish_reason": reason}]}
    usage = response.get("usage") or {}
    if isinstance(usage, dict) and "input_tokens" in usage and "output_tokens" in usage:
        read = token_count(usage, "cache_read_input_tokens")
        written = token_count(usage, "cache_creation_input_tokens")
        result["usage"] = {"prompt_tokens": token_count(usage, "input_tokens") + read + written,
                           "completion_tokens": usage["output_tokens"], "prompt_cache_hit_tokens": read,
                           "prompt_cache_miss_tokens": token_count(usage, "input_tokens") + written,
                           "cache_creation_input_tokens": written}
    return result


def _ca_file(name: str) -> str | None:
    path = os.environ.get(name)
    if path and not Path(path).is_file():
        print(f"ases-agent: warning: {name} file is missing", file=sys.stderr, flush=True)
        return None
    return path or None


def _model_error(status: int, body: bytes) -> bool:
    text = body.lower()
    return (status in {400, 404} and not context_error(status, body) and b"response_format" not in text
            and bool(re.search(rb"\bmodels?\b|\bmodel[_-]", text)))


def attempt_transport(profile: ModelProfile, *, anthropic: bool, original_model: str | None = None,
                      max_calls: int | None = None) -> Upstream:
    base = profile.base_url.rstrip("/")
    if anthropic and not base.endswith("/v1"):
        base += "/v1"
    handlers = [KeepEndpoint()]
    cafile, extra = _ca_file("SSL_CERT_FILE"), _ca_file("NODE_EXTRA_CA_CERTS")
    if base.startswith("https://"):
        context = ssl.create_default_context(cafile=cafile)
        if cafile is None and os.environ.get("SSL_CERT_FILE"):
            default = ssl.get_default_verify_paths().openssl_cafile
            if default and Path(default).is_file():
                context.load_verify_locations(cafile=default)
        if extra:
            context.load_verify_locations(cafile=extra)
        handlers.append(HTTPSHandler(context=context))
    opener = build_opener(*handlers)  # ProxyHandler uses HTTP(S)_PROXY and NO_PROXY.
    model = profile.model
    tried_original = False
    model_lock, calls_lock = Lock(), Lock()
    calls = 0

    def send(method: str, path: str, body: bytes | None, headers: dict,
             selected: str) -> tuple[int, list[tuple[str, str]], bytes]:
        nonlocal calls
        url = base + path.removeprefix("/v1")
        if anthropic:
            url = base + "/messages"
            request = _messages_request({**json_object(body or b""), "model": selected})
            body = encode_request(request)
            headers = {**headers, "anthropic-version": "2023-06-01", "Content-Length": str(len(body))}
        elif body is not None and selected != profile.model:
            body = encode_request({**json_object(body), "model": selected})
            headers = {**headers, "Content-Length": str(len(body))}
        request = Request(url, data=body, headers=headers, method=method)
        with calls_lock:
            if max_calls is not None and calls >= max_calls:
                error = {"message": BUDGET_EXHAUSTED_MESSAGE, "code": "budget_exhausted"}
                return 429, [("Content-Type", "application/json")], encode_request({"error": error})
            calls += 1
        try:
            response = opener.open(request, timeout=profile.timeout_s)
        except HTTPError as exc:
            response = exc
        with response:
            payload = response.read()
            if anthropic and 200 <= response.status < 300:
                payload = encode_request(_chat_response(json_object(payload)))
            return response.status, list(response.headers.items()), payload

    def forward(method: str, path: str, body: bytes | None, headers: dict) -> tuple[int, list[tuple[str, str]], bytes]:
        nonlocal model, tried_original
        with model_lock:
            selected = model
        response = send(method, path, body, headers, selected)
        # "This model does not support thinking" is an option rejection.
        # Let the main client remove the option without switching model aliases.
        if (response[0] == 400 and b"thinking" in response[2].lower()
                and json_object(body or b"").get("thinking") == {"type": "disabled"}):
            return response
        if not original_model or original_model == selected or not _model_error(response[0], response[2]):
            return response
        with model_lock:
            if not tried_original:
                tried_original = True
                response = send(method, path, body, headers, original_model)
                if 200 <= response[0] < 300:
                    model = original_model
                return response
            selected = model
        if selected == original_model:
            # A concurrent caller already confirmed the original route.
            return send(method, path, body, headers, selected)
        return response

    return forward
