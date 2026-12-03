"""JSON-lines driver executed inside the RLM sandbox with only the standard library."""

import io
import json
import os
import sys
import traceback
from contextlib import redirect_stderr, redirect_stdout
from typing import BinaryIO

MAX_FRAME_BYTES = 8 * 1024 * 1024
MAX_BATCH_SIZE = 64
MAX_ANSWER_CHARS = 128_000


def encode(message: dict) -> bytes:
    return json.dumps(message, ensure_ascii=False).encode("utf-8", errors="backslashreplace") + b"\n"


class Output(io.TextIOBase):
    def __init__(self, limit: int) -> None:
        self.remaining = limit
        self.chars = 0
        self.parts: list[str] = []

    def write(self, text: str) -> int:
        size = len(text)
        self.chars += size
        if self.remaining and text:
            kept = text[:self.remaining]
            self.parts.append(kept)
            self.remaining -= len(kept)
        return size


def serve(context_path: str, batch: bool, reader: BinaryIO, writer: BinaryIO) -> None:
    def send(message: dict) -> None:
        writer.write(encode(message))
        writer.flush()

    def query(prompts: list[str]) -> list[str]:
        if not isinstance(prompts, list) or any(not isinstance(prompt, str) for prompt in prompts):
            raise TypeError("LLM prompts must be strings")
        if not prompts:
            return []
        if len(prompts) > MAX_BATCH_SIZE:
            raise ValueError(f"Use at most {MAX_BATCH_SIZE} prompts per batch")
        too_large = ["llm_query error: prompt data exceeds the REPL transport limit. Split it into smaller pieces."]
        if sum(map(len, prompts)) >= MAX_FRAME_BYTES:
            return too_large * len(prompts)
        frame = encode({"op": "query", "prompts": prompts})
        if len(frame) > MAX_FRAME_BYTES:
            return too_large * len(prompts)
        writer.write(frame)
        writer.flush()
        return json.loads(reader.readline(MAX_FRAME_BYTES))["answers"]

    def llm_query(prompt: str) -> str:
        return query([prompt])[0]

    with open(context_path, encoding="utf-8") as source:
        scope = json.load(source)
    scope.update(__name__="__main__", llm_query=llm_query)
    if batch:
        scope["llm_query_batch"] = query
    send({"op": "ready"})
    while line := reader.readline(MAX_FRAME_BYTES):
        request = json.loads(line)
        output = Output(request["output_limit"])
        answer = error = None
        with redirect_stdout(output), redirect_stderr(output):
            try:
                if request["op"] == "exec":
                    exec(compile(request["code"], "<rlm>", "exec"), scope)
                else:
                    value = scope[request["name"]]
                    answer = ", ".join(map(str, value)) if isinstance(value, list) else str(value)
                    if len(answer) > MAX_ANSWER_CHARS:
                        answer = None
                        error = f"FINAL_VAR value exceeds {MAX_ANSWER_CHARS} characters. Shorten it and try again."
            except BaseException as exc:
                output.writelines(traceback.format_exception_only(exc))
                if request["op"] == "value":
                    error = "Could not read the FINAL_VAR value. Define the variable or use FINAL(...)."
        send({"op": "result", "stdout": "".join(output.parts), "stdout_chars": output.chars,
              "answer": answer, "error": error})


def main() -> None:
    # Give the protocol its own pipes. Python print is captured per block, and native
    # writes or subprocess output on the usual descriptors cannot corrupt the protocol.
    with os.fdopen(os.dup(0), "rb") as reader, os.fdopen(os.dup(1), "wb") as writer:
        with open(os.devnull, "r+b") as sink:
            for fd in (0, 1, 2):
                os.dup2(sink.fileno(), fd)
        serve(sys.argv[1], "--batch" in sys.argv[2:], reader, writer)


if __name__ == "__main__":
    main()
