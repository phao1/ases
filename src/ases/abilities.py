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
    # Only the frozen one-out design may retain dependants of a disabled switch.
    if knockout is not None:
        if knockout not in ALL or enabled != set(ALL) - {knockout}:
            raise ValueError("单关式消融必须且只能关闭指定的一项能力。")
        return tuple(ability for ability in ALL if ability in enabled)
    for ability, needs in NEEDS.items():
        if ability in enabled and (missing := [need for need in needs if need not in enabled]):
            raise ValueError(f"开启能力 {ability} 时需要同时开启 {'、'.join(missing)}。")
    return tuple(ability for ability in ALL if ability in enabled)


def techniques(selected: Sequence[str]) -> Techniques:
    # The hierarchy still needs its tree when direct address lookup is disabled.
    return Techniques(index="knowledge" if "knowledge" in selected or "overview" in selected else "code",
                      protocol="v2" if "board" in selected else "v1",
                      global_view="auto" if "overview" in selected else "off",
                      verify="auto" if "verify" in selected else "off",
                      consult="auto" if "consult" in selected else "off",
                      recursive="auto" if "recursive" in selected else "off")
