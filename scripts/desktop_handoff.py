"""Render a pending v4 handoff from fixed instructions and a narrow field allowlist."""

from pathlib import Path

from scripts.desktop_capabilities import PROOF_FIELDS, ROUTE
from scripts.desktop_loop import _Error

_DOCS = Path(__file__).resolve().parents[1] / "docs" / "desktop-loop"


def _section(name: str, heading: str) -> str:
    text = (_DOCS / name).read_text(encoding="utf-8")
    sections = [part for part in text.split("\n## ")[1:] if part.splitlines()[0].split(" · ")[0] == heading]
    if len(sections) != 1:
        raise _Error("template_missing")
    return sections[0].split("\n", 1)[1].strip()


def render(state: dict | None) -> str:
    """Never copy job IDs, plan digests, arbitrary evidence or raw output into a message."""
    if not state or state["phase"] not in ("WAIT_DIAGNOSIS", "WAIT_CODE"):
        raise _Error("prompt_unavailable")
    coding = state["phase"] == "WAIT_CODE"
    tech = state["technique"]
    number = 7 + state["round"] + int(coding)
    mode = "诊断" if not coding else "工程修复" if state["mode"] == "REPAIR" else "研发"
    lines = [
        f"ASES Loop v4，EXP-{number:03}，{mode}，技术 {tech}，目标 completion。",
        f"N={state['nonce']}，R4={state['rules']}，P={state['head']}，B={state['base']}。",
        "先查远端 eval 等于 P，从 R4 读取 docs/desktop-loop/V4.md、V4-PLAN.md、V4-EVENTS.md。",
        "本机已核实的脱敏证据（含反例与未知）\n【DSH 补入后发送】",
    ]
    if not coding:
        stage = state["stage"]
        following = ROUTE[stage + 1] if stage + 1 < len(ROUTE) else "无"
        lines.append(f"本轮判定 {state['verdict']}，原因 {state['reason']}，下一技术 {following}。")
        if state["extra_read"]:
            lines.append("本轮已补证一次，不能再次 READ。")
    elif mode == "研发":
        lines.append(_section("V4-PLAN.md", tech))
        lines.append("本机逐题核验字段为 " + "、".join(PROOF_FIELDS[tech]) + "。")
    lines.append(_section("V4-PROMPTS.md", mode).replace("<N>", state["nonce"]).replace("<P>", state["head"]))
    return "\n\n".join(lines)
