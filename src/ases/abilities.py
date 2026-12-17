"""The evaluation agent's selectable abilities and their prerequisites."""

from collections.abc import Sequence

from ases.core.techniques import Techniques

NEEDS = {
    "map": (),
    "knowledge": ("map",),
    "experts": ("map",),
    "overview": ("map", "knowledge"),
    "board": (),
    "verify": ("board",),
    "consult": ("experts", "board"),
    "recursive": ("map", "knowledge", "experts", "board"),
}
ALL = tuple(NEEDS)
CONFIG_FILE = "agent_config.json"


def without(knockout: str) -> tuple[str, ...]:
    """Drop the requested ability and all of its transitive dependants."""
    if knockout not in ALL:
        raise ValueError("请指定要关闭的能力。")
    disabled = {knockout}
    while dependants := {name for name, needs in NEEDS.items() if disabled.intersection(needs)} - disabled:
        disabled.update(dependants)
    return tuple(name for name in ALL if name not in disabled)


def validate(selected: Sequence[str] | None = None, *, knockout: str | None = None) -> tuple[str, ...]:
    if selected is None:
        selected = ALL
    if not isinstance(selected, Sequence) or isinstance(selected, (str, bytes, bytearray)):
        raise ValueError("能力设置必须是列表。")
    enabled: set[str] = set()
    for ability in selected:
        if not isinstance(ability, str) or ability not in NEEDS:
            raise ValueError("包含无法识别的能力，请从能力列表中选择。")
        if ability in enabled:
            raise ValueError(f"能力 {ability} 重复选择。")
        enabled.add(ability)
    for ability, needs in NEEDS.items():
        if ability in enabled and (missing := [need for need in needs if need not in enabled]):
            raise ValueError(f"开启能力 {ability} 时需要同时开启 {'、'.join(missing)}。")
    result = tuple(ability for ability in ALL if ability in enabled)
    if knockout is not None and result != without(knockout):
        raise ValueError("单关式消融应关闭指定能力和所有依赖它的能力。")
    return result


def techniques(selected: Sequence[str]) -> Techniques:
    return Techniques(index="knowledge" if "knowledge" in selected else "code",
                      protocol="v2" if "board" in selected else "v1",
                      global_view="auto" if "overview" in selected else "off",
                      verify="auto" if "verify" in selected else "off",
                      consult="auto" if "consult" in selected else "off",
                      recursive="auto" if "recursive" in selected else "off")
