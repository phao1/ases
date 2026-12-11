"""Use the attempt's injected HTTP proxy, certificate authorities and model endpoint."""

import json
import os
import ssl
from urllib.error import HTTPError
from urllib.request import HTTPSHandler, Request, build_opener

from ases.eval_platform import KeepEndpoint
from ases.gateway.chat import encode_request, token_count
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
    blocks = response["content"]
    text = "".join(block["text"] for block in blocks if block["type"] == "text")
    calls = [{"type": "function", "id": block["id"], "function": {"name": block["name"],
              "arguments": json.dumps(block["input"], ensure_ascii=False)}} for block in blocks if block["type"] == "tool_use"]
    message = {"role": "assistant", "content": text, **({"tool_calls": calls} if calls else {})}
    reason = {"max_tokens": "length", "tool_use": "tool_calls"}.get(response.get("stop_reason"), "stop")
    result = {"choices": [{"message": message, "finish_reason": reason}]}
    usage = response.get("usage") or {}
    if "input_tokens" in usage and "output_tokens" in usage:
        read = token_count(usage, "cache_read_input_tokens")
        written = token_count(usage, "cache_creation_input_tokens")
        result["usage"] = {"prompt_tokens": token_count(usage, "input_tokens") + read + written,
                           "completion_tokens": usage["output_tokens"], "prompt_cache_hit_tokens": read,
                           "prompt_cache_miss_tokens": token_count(usage, "input_tokens") + written,
                           "cache_creation_input_tokens": written}
    return result


def attempt_transport(profile: ModelProfile, *, anthropic: bool) -> Upstream:
    base = profile.base_url.rstrip("/")
    if anthropic and not base.endswith("/v1"):
        base += "/v1"
    handlers = [KeepEndpoint()]
    if base.startswith("https://"):
        context = ssl.create_default_context(cafile=os.environ.get("SSL_CERT_FILE") or None)
        if extra := os.environ.get("NODE_EXTRA_CA_CERTS"):
            context.load_verify_locations(cafile=extra)
        handlers.append(HTTPSHandler(context=context))
    opener = build_opener(*handlers)  # ProxyHandler uses HTTP(S)_PROXY and NO_PROXY.

    def forward(method: str, path: str, body: bytes | None, headers: dict) -> tuple[int, list, bytes]:
        url = base + path.removeprefix("/v1")
        if anthropic:
            url = base + "/messages"
            body = encode_request(_messages_request(json.loads(body)))
            headers = {**headers, "anthropic-version": "2023-06-01", "Content-Length": str(len(body))}
        request = Request(url, data=body, headers=headers, method=method)
        try:
            response = opener.open(request, timeout=profile.timeout_s)
        except HTTPError as exc:
            response = exc
        with response:
            payload = response.read()
            if anthropic and 200 <= response.status < 300:
                payload = encode_request(_chat_response(json.loads(payload)))
            return response.status, list(response.headers.items()), payload

    return forward
