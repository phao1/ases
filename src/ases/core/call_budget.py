"""Attempt-local call accounting for bounded fan-out and final answer checks."""

from threading import Lock

from ases.gateway.client import BudgetExhausted, ChatResult, LLMClient


class CallBudget:
    def __init__(self, client: LLMClient, limit: int | None = None) -> None:
        self.client = client
        self.limit = limit
        self.calls = 0
        self.denied = False
        self.split = False
        self._lock = Lock()

    def remaining(self, reserve: int = 0) -> int:
        assert self.limit is not None
        with self._lock:
            return 0 if self.denied else max(0, self.limit - self.calls - reserve)

    def chat(self, messages: list[dict], *, run_id: str, window: int, max_tokens: int = 1500,
             json_mode: bool = False, temperature: float = 0.0) -> ChatResult:
        with self._lock:
            if self.split and (self.denied or self.limit is not None and self.calls >= self.limit):
                raise BudgetExhausted("Task call cap reached")
            self.calls += 1
        try:
            return self.client.chat(messages, run_id=run_id, window=window, max_tokens=max_tokens,
                                    json_mode=json_mode, temperature=temperature)
        except BudgetExhausted:
            with self._lock:
                self.denied = True
            raise


def account(client: LLMClient, limit: int) -> CallBudget:
    if isinstance(client, CallBudget):
        if client.limit is None:
            client.limit = limit
        return client
    return CallBudget(client, limit)
