"""Read local InferHub review responses without persisting the wire data."""

from http.client import HTTPException, HTTPResponse
from io import BytesIO

from ases.gateway.chat import json_object

_JSON_LIMIT = 256 * 1024
# Leave room for per-token envelopes on a 16K retry. The answer itself is still bounded.
_STREAM_LIMIT = 16 * 1024 * 1024


class AnalysisError(ValueError):
    """Only fixed diagnostic messages may be surfaced to the user."""


class RouteError(AnalysisError):
    """The selected model or route was unavailable at this API."""


def _hint(result: dict) -> str:
    # A provider's free-text error may repeat request data. Show only known codes.
    error = result.get("error", result)
    if isinstance(error, dict):
        for field in ("code", "type"):
            code = error.get(field)
            if code in ("model_not_found", "unknown_model", "model_not_supported"):
                return f"服务报告模型不存在或不可用（{code}），请核对模型 ID 和访问权限。"
            if code in ("authentication_error", "invalid_api_key", "permission_denied_error"):
                return f"服务报告鉴权或权限错误（{code}）。"
    return ""


def _stream(source: HTTPResponse | BytesIO, path: str) -> dict:
    """Keep only the first answer's text, with an explicit end marker or finish reason."""
    remaining = _STREAM_LIMIT
    text = []
    reason = None
    saw_reasoning = False
    while True:
        line = source.readline(remaining + 1)
        if not line:
            if not reason:
                raise AnalysisError(f"InferHub {path} 流式响应中断，未收到结束标记。")
            break
        remaining -= len(line)
        if remaining < 0:
            raise AnalysisError("InferHub 流式响应超过读取上限。")
        line = line.strip()
        if not line.startswith(b"data:"):
            continue  # SSE comments, event names and keepalives
        data = line[5:].strip()
        if data == b"[DONE]":
            break
        event = json_object(data)
        if not event:
            raise AnalysisError(f"InferHub {path} 流式响应格式有误。")
        kind = event.get("type")
        if event.get("error") or kind == "error":
            raise AnalysisError(f"InferHub {path} 在流式响应中返回错误（HTTP 200）。{_hint(event)}")
        if path == "/v1/messages":
            if kind == "message_stop":
                break
            delta = event.get("delta") or {}
            if kind == "message_delta":
                reason = delta.get("stop_reason") or reason
            elif kind == "content_block_start":
                block = event.get("content_block") or {}
                if block.get("type") == "text":
                    text.append(block.get("text", ""))
                elif block.get("type") == "thinking" and block.get("thinking"):
                    saw_reasoning = True
            elif kind == "content_block_delta" and delta.get("type") == "thinking_delta":
                saw_reasoning |= bool(delta.get("thinking"))
            elif kind == "content_block_delta" and delta.get("type") == "text_delta":
                text.append(delta["text"])
        else:
            for choice in event.get("choices") or []:
                if choice.get("index", 0) != 0:
                    continue
                reason = choice.get("finish_reason") or reason
                delta = choice.get("delta") or {}
                saw_reasoning |= bool(delta.get("reasoning_content") or delta.get("reasoning"))
                content = delta.get("content")
                if content is not None:
                    text.append(content)
    answer = "".join(text)
    if len(answer.encode()) > _JSON_LIMIT:
        raise AnalysisError("InferHub 分析正文超过读取上限。")
    if path == "/v1/messages":
        return {"content": [{"type": "text", "text": answer}], "stop_reason": reason,
                "saw_reasoning": saw_reasoning}
    return {"choices": [{"message": {"content": answer}, "finish_reason": reason}],
            "saw_reasoning": saw_reasoning}


def read_response(response: HTTPResponse, path: str) -> dict:
    mime = response.getheader("Content-Type", "")
    mime = mime.lower() if isinstance(mime, str) else ""
    if response.status != 200:
        error = RouteError if response.status in (404, 405) else AnalysisError
        hint = ""
        if "json" in mime:
            try:
                hint = _hint(json_object(response.read(8192)))
            except (OSError, HTTPException):
                pass  # Preserve the known HTTP status even if the body is unavailable.
        raise error(f"InferHub {path} 返回 HTTP {response.status}。{hint}")
    if path != "/v1/models" and mime.startswith("text/event-stream"):
        return _stream(response, path)
    # Some local proxies return a single JSON object or omit the SSE content type.
    body = response.read((_JSON_LIMIT if path == "/v1/models" else _STREAM_LIMIT) + 1)
    if path != "/v1/models" and body.lstrip().startswith((b"data:", b"event:", b":")):
        return _stream(BytesIO(body), path)
    if len(body) > _JSON_LIMIT:
        raise AnalysisError("InferHub 响应超过读取上限。")
    result = json_object(body)
    if result.get("error"):
        raise AnalysisError(f"InferHub {path} 返回错误对象（HTTP 200）。{_hint(result)}")
    return result
