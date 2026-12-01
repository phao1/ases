from ases import config
from ases.bench.schema import RunResult, Task, read_results, read_tasks, write_jsonl
from ases.gateway.client import FakeClient, gateway_base_url


def test_cost_and_peak():
    assert config.cost_usd("deepseek-flash", 1_000_000, 0, 0, peak=False) == 0.003
    assert config.cost_usd("deepseek-flash", 0, 1_000_000, 1_000_000, peak=True) == 1.5


def test_gateway_url_sanitizes_run_id():
    assert gateway_base_url("A/t2 k4", 10000, 18080) == "http://127.0.0.1:18080/r/A_t2_k4/w/10000/v1"


def test_fake_client_records_calls():
    c = FakeClient(replies=["hi"])
    assert c.chat([{"role": "user", "content": "x"}], run_id="r", window=10).text == "hi"
    assert c.calls[0]["window"] == 10


def test_schema_roundtrip(tmp_path):
    t = Task(id="t", type="T2", repo_seed=1, repo_tokens=100, prompt="p", answer=3)
    write_jsonl(tmp_path / "t.jsonl", [t])
    assert read_tasks(tmp_path / "t.jsonl") == [t]
    r = RunResult(task_id="t", group="A", run_id="x", success=True)
    write_jsonl(tmp_path / "r.jsonl", [r])
    assert read_results(tmp_path / "r.jsonl") == [r]
