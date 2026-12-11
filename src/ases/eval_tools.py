"""Expose ASES repository tools to a benchmark's model gateway."""

import json
from dataclasses import dataclass, field

from ases import tokens
from ases.gateway.client import ChatResult, LLMError, ProxyClient


def _tool(name: str, description: str, required: list[str], **fields: str) -> dict:
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": {key: {"type": typ} for key, typ in fields.items()},
        "required": required, "additionalProperties": False}}}


TOOLS = {
    "read_file": _tool("Read", "Read numbered lines of a file in the checkout.", ["file"],
                       file="string", start_line="integer", end_line="integer"),
    "replace": _tool("Edit", "Replace one exact and unambiguous text match in a file.", ["file", "old", "new"],
                     file="string", old="string", new="string"),
    "create_file": _tool("Write", "Create a new text file in the checkout.", ["file", "content"],
                         file="string", content="string"),
    "list_files": _tool("LS", "List repository paths under an optional prefix.", [],
                        prefix="string", page="integer"),
    "grep": _tool("Grep", "Search repository text for a regular expression.", ["pattern"],
                  pattern="string", path="string", ignore_case="boolean", page="integer"),
}
ACTIONS = {schema["function"]["name"]: action for action, schema in TOOLS.items()}


@dataclass
class ToolExchange:
    run_id: str
    call: dict = field(default_factory=dict)
    assistant: dict = field(default_factory=dict)
    previous: list[dict] = field(default_factory=list)

    def observed(self, result: str) -> None:
        if self.call:
            self.previous = [self.assistant,
                             {"role": "tool", "tool_call_id": self.call["id"],
                              "content": tokens.truncate_to(result, 512)}]
            self.call = {}
            self.assistant = {}


class EvalToolClient(ProxyClient):
    def __init__(self, *, exchange: ToolExchange, **kwargs):
        super().__init__(**kwargs)
        self.exchange = exchange

    def chat(self, messages: list[dict], *, run_id: str, window: int, max_tokens: int = 1500,
             json_mode: bool = False, temperature: float = 0.0) -> ChatResult:
        if run_id != self.exchange.run_id:
            return super().chat(messages, run_id=run_id, window=window, max_tokens=max_tokens,
                                json_mode=json_mode, temperature=temperature)
        system, *rest = messages
        instructions = ("\nFor a repository operation, call one matching function. For any other ASES action, "
                        "including done, reply with the single action JSON object described above.")
        messages = [{**system, "content": system["content"] + instructions}, *rest, *self.exchange.previous]
        self.exchange.previous = []
        body = {"model": self.model, "messages": messages, "tools": list(TOOLS.values()),
                "parallel_tool_calls": False, "max_tokens": max_tokens, "temperature": temperature, "stream": False}
        result = self.complete(body, run_id=run_id, window=window)
        message = result.raw["choices"][0].get("message")
        if not isinstance(message, dict):
            raise LLMError("Invalid chat completion message")
        calls = message.get("tool_calls")
        if not calls:
            return result
        if not isinstance(calls, list) or len(calls) != 1 or not isinstance(calls[0], dict):
            raise LLMError("Expected one tool call in this ASES turn")
        call = calls[0]
        function = call.get("function")
        if not isinstance(function, dict) or not isinstance(call.get("id"), str) or not call["id"]:
            raise LLMError("Model returned an incomplete tool call")
        name, arguments = function.get("name"), function.get("arguments")
        if not isinstance(name, str) or name not in ACTIONS or not isinstance(arguments, str):
            raise LLMError("Model returned an unknown tool or invalid arguments")
        args = json.loads(arguments)
        if not isinstance(args, dict):
            raise LLMError("Tool arguments must be a JSON object")
        self.exchange.call = {"type": "function", "id": call["id"], "function": {"name": name, "arguments": arguments}}
        self.exchange.assistant = {"role": "assistant", "content": message.get("content"), "tool_calls": [self.exchange.call]}
        if "reasoning_content" in message:
            self.exchange.assistant["reasoning_content"] = message["reasoning_content"]
        result.text = json.dumps({"action": ACTIONS[name], "args": args})
        return result
