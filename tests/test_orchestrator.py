"""Orchestrator flows with a scripted FakeClient over a tiny fixture repository."""
import gzip
import json
import textwrap
from pathlib import Path

import pytest

from ases import tokens
from ases.bench.schema import Task
from ases.bench.synth.tasks import make_tasks
from ases.core import orchestrator as orch
from ases.core.bash import BashResult
from ases.gateway.client import FakeClient


def _write(root: Path, rel: str, src: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(textwrap.dedent(src).lstrip(), encoding="utf-8", newline="\n")


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/a.py", """
        from pkg import b

        RATE = 3


        def entry(amount: int) -> int:
            \"\"\"Entry point.\"\"\"
            return b.step(amount * RATE)
        """)
    _write(tmp_path, "pkg/b.py", """
        RATE = 7
        FEE = 5


        def step(amount: int) -> int:
            return amount + FEE
        """)
    _write(tmp_path, "tests/test_visible.py", """
        from pkg import a


        def test_entry():
            assert a.entry(2) == 11
        """)
    return tmp_path


def _act(action: str, scratch: str = "", **args) -> str:
    return json.dumps({"scratchpad": scratch, "action": action, "args": args})


def test_manual_done_requires_current_verification_without_recovery_options(repo: Path):
    task = Task("manual", "U1", 0, 0, "Update the fee.")
    llm = FakeClient(replies=[
        _act("replace", file="pkg/b.py", old="FEE = 5", new="FEE = 4"),
        _act("done", summary="unchecked"),
        _act("bash", command="pytest -q"),
        _act("done", summary="verified"),
    ])
    options = orch.EditOptions(bash=lambda *_: BashResult("2 passed in 0.02s", returncode=0))
    out = orch.solve(task, repo, llm=llm, pi=None, run_id="manual", window=32000, standalone=True,
                     multi_agent=False, max_steps=4, edit_options=options)
    assert len(llm.calls) == 4 and "Cannot finish" in llm.calls[2]["messages"][1]["content"]
    assert out.answer_text == "verified" and "error" not in out.meta


def _ecc_prompt_messages(tmp_path: Path, **options) -> bytes:
    task = make_tasks(1001, 42000, tmp_path)[0]
    repo = tmp_path / "repos" / "1001-42000"
    llm = FakeClient(replies=[
        _act("read_symbol", symbol="shop.inventory.quote_delivery"),
        _act("ask_region", "quote_delivery calls apply_delivery", region="r7",
             question="Which modules implement the delivery path?"),
        json.dumps({"answer": "inventory applies the tier rule and calls risk.apply_delivery.",
                    "evidence": ["shop/inventory.py:23", "shop/risk.py:12"],
                    "outside_dependencies": ["shop.config.GOLD_OFF", "shop.config.PERCENT"]}),
        _act("read_symbol", "verify the gold rule", symbol="shop.inventory.apply_delivery"),
        _act("read_symbol", "gold subtracts 49", symbol="shop.risk.apply_delivery"),
        _act("calc", "risk multiplies by 116 and floors by 100", expr="(4480 - 49) * 116 // 100"),
        _act("answer", value=5139, derivation="Gold rule in inventory.py:18; rate in risk.py:13."),
    ])
    outcome = orch.solve(task, repo, llm=llm, pi=None, run_id="prompt-fixture", window=10000, **options)
    assert outcome.answer_text.endswith(f"ANSWER={task.answer}")
    assert outcome.meta["regions"] == 11
    assert len(llm.calls) == 7 and llm.calls[2]["run_id"] == "prompt-fixture.expert"
    return (json.dumps([call["messages"] for call in llm.calls], ensure_ascii=False) + "\n").encode()


@pytest.mark.parametrize("options", [{}, {"protocol": "v1"}], ids=["default", "explicit-v1"])
def test_ecc_qa_prompts_are_byte_identical(tmp_path: Path, options: dict):
    # Captured at fa7431d before the scale changes.
    fixture = Path(__file__).with_name("fixtures") / "ecc-v1-42k-qa-messages.json.gz"
    old_grep = '- grep {"pattern": "<python regex>"}           -> matching lines file:line'
    previous = json.dumps(old_grep)[1:-1].encode()
    current = json.dumps(orch.GREP_TOOL)[1:-1].encode()
    messages = _ecc_prompt_messages(tmp_path, **options)
    assert messages.count(current) == 6
    assert messages.replace(current, previous) == gzip.decompress(fixture.read_bytes())


def test_qa_flow_traces_and_answers(repo: Path):
    llm = FakeClient(replies=[
        _act("read_symbol", "start at entry", symbol="pkg.a.entry"),
        _act("read_symbol", "entry: 2*3=6 -> b.step", symbol="pkg.b.step"),
        _act("answer", "6+5=11", value=11, derivation="2*RATE(3)=6; +FEE(5)=11"),
    ])
    task = Task(id="q", type="T2", repo_seed=0, repo_tokens=0, prompt="What does pkg.a.entry(2) return?")
    out = orch.solve(task, repo, llm=llm, pi=None, run_id="C-q", window=10000)
    assert out.answer_text.strip().endswith("ANSWER=11")
    assert out.meta["steps"] == 3
    # Observations from read_symbol must reach the next prompt (with constant values).
    second_prompt = llm.calls[1]["messages"][1]["content"]
    assert "RATE = 3" in second_prompt and "start at entry" in second_prompt
    assert "entry: 2*3=6" in llm.calls[2]["messages"][1]["content"]
    for call in llm.calls:
        assert call["window"] == 10000 and call["run_id"] == "C-q"
        est = sum(tokens.estimate(m["content"]) for m in call["messages"])
        assert est + call["max_tokens"] <= 10000


@pytest.mark.parametrize(("multi_agent", "value"), (
    (True, ["risk.format_line", "tax.WeeklyLimit"]),
    (False, "risk.format_line, tax.WeeklyLimit"),
))
def test_audit_qa_renders_answers_and_guides_multi_agent_only(repo: Path, multi_agent: bool,
                                                              value: list[str] | str) -> None:
    llm = FakeClient(replies=[_act("answer", value=value, derivation="Compared the helpers.")])
    task = Task(id="audit", type="T6", repo_seed=0, repo_tokens=0, prompt="Find all audit violations.")
    out = orch.solve(task, repo, llm=llm, pi=None, run_id="audit-run", window=10000, multi_agent=multi_agent)
    assert out.answer_text.splitlines()[-1] == "ANSWER=risk.format_line, tax.WeeklyLimit"
    [call] = llm.calls
    system = call["messages"][0]["content"]
    assert (orch.AUDIT_GUIDANCE in system) is multi_agent
    assert ("ask_region" in system) is multi_agent


def test_qa_invalid_action_and_step_limit(repo: Path):
    llm = FakeClient(responder=lambda msgs: "not json at all")
    task = Task(id="q", type="T2", repo_seed=0, repo_tokens=0, prompt="?")
    idx = orch.build_index(repo, llm=None, run_id="r", window=10000)
    out = orch.solve_qa(task, repo, idx, llm=llm, run_id="r", window=10000, max_steps=3)
    assert out.meta.get("error") == "step limit"
    assert "Invalid or unknown action" in llm.calls[-1]["messages"][1]["content"]


def test_compose_respects_budget_with_huge_observations(repo: Path):
    idx = orch.build_index(repo, llm=None, run_id="r", window=10000)
    st = orch.LoopState(task_text="t", scratchpad="s")
    st.observations = ["x " * 20000 for _ in range(5)]
    msgs = orch._compose(orch._system("qa"), idx.repo_map, st, 10000, idx.budgets)
    est = sum(tokens.estimate(m["content"]) for m in msgs)
    assert est + orch.MAX_OUTPUT <= 10000


def test_edit_flow_replace_and_done(repo: Path):
    # Introduce a bug: FEE wrong; the test expects 11.
    b = repo / "pkg/b.py"
    b.write_text(b.read_text(encoding="utf-8").replace("FEE = 5", "FEE = 4"), encoding="utf-8", newline="\n")
    llm = FakeClient(replies=[
        _act("done", "premature"),                      # rejected: no edit yet / tests failing
        _act("read_symbol", "look at step", symbol="pkg.b.step"),
        _act("replace", "fix FEE", file="pkg/b.py", old="FEE = 4", new="FEE = 5"),
        _act("run_tests", "verify"),
        _act("done", "fixed", summary="Restore FEE to 5"),
    ])
    task = Task(id="e", type="T4", repo_seed=0, repo_tokens=0, prompt="Fix the failing test.")
    out = orch.solve(task, repo, llm=llm, pi=None, run_id="C-e", window=10000)
    assert out.answer_text == "Restore FEE to 5"
    assert "FEE = 5" in b.read_text(encoding="utf-8")
    first_user = llm.calls[0]["messages"][1]["content"]
    assert "run_tests (initial)" in first_user
    assert "Cannot finish" in llm.calls[1]["messages"][1]["content"]


def test_replace_requires_unique_match(repo: Path):
    out = orch._apply_replace(repo, "pkg/b.py", "RATE", "RATE2")  # occurs once -> ok
    assert out.startswith("replace applied") or "occurs" in out
    out = orch._apply_replace(repo, "pkg/b.py", "amount", "x")    # occurs several times
    assert "occurs" in out
    out = orch._apply_replace(repo, "../etc/passwd", "a", "b")
    assert "failed" in out


def test_budgets_scale():
    small, big = orch.Budgets.for_window(10000), orch.Budgets.for_window(100000)
    assert small.map_max <= 3000 and big.map_max > small.map_max
    assert big.obs_keep >= small.obs_keep and big.region_cap == 60000


def test_oversized_task_terminates_before_call(repo: Path):
    idx = orch.build_index(repo, llm=None, run_id="r", window=10000)
    st = orch.LoopState(task_text="question" * 10000, observations=["tiny"])
    with pytest.raises(ValueError, match="context window"):
        orch._compose(orch._system("qa"), idx.repo_map, st, 10000, idx.budgets)


def test_single_agent_ablation_has_no_helpers(repo: Path):
    assert "ask_region" in orch._system("qa") and "ask_region" not in orch._system("qa", False)
    assert "delegate" in orch._system("edit") and "delegate" not in orch._system("edit", False)
    llm = FakeClient(replies=[
        _act("ask_region", "try a helper", region="r0", question="?"),
        _act("answer", "", value=11, derivation="x"),
    ])
    task = Task(id="q", type="T2", repo_seed=0, repo_tokens=0, prompt="What does pkg.a.entry(2) return?")
    out = orch.solve(task, repo, llm=llm, pi=None, run_id="C1-q", window=10000, multi_agent=False)
    assert out.meta["multi_agent"] is False and len(llm.calls) == 2   # no expert call was made
    assert "Invalid or unknown action 'ask_region'" in llm.calls[1]["messages"][1]["content"]
    assert "Regions for ask_region" not in llm.calls[0]["messages"][1]["content"]


def test_last_step_demands_an_answer(repo: Path):
    llm = FakeClient(responder=lambda msgs: (
        _act("answer", "", value=11, derivation="x") if "last step" in msgs[-1]["content"]
        else _act("grep", "keep looking", pattern="RATE")))
    task = Task(id="q", type="T2", repo_seed=0, repo_tokens=0, prompt="What does pkg.a.entry(2) return?")
    idx = orch.build_index(repo, llm=None, run_id="r", window=10000)
    out = orch.solve_qa(task, repo, idx, llm=llm, run_id="r", window=10000, max_steps=4)
    assert out.answer_text.endswith("ANSWER=11") and len(llm.calls) == 4
