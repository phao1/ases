"""Glossary labels and display wording for existing portal copy."""

from __future__ import annotations

import re
from html import escape


def token_size(tokens: int) -> str:
    if tokens >= 1_000_000:
        return f"{tokens / 1_000_000:.3f}".rstrip("0").rstrip(".") + "M"
    if tokens >= 1000:
        return f"{tokens / 1000:.3f}".rstrip("0").rstrip(".") + "K"
    return str(tokens)


def window_phrase(tokens: int) -> str:
    return f"每次最多 {token_size(tokens)} token"


def name_markup(glossary: dict, section: str, code: str, *, help_button: bool = True) -> str:
    name = escape(glossary[section][code]["name"])
    tip = group_help(glossary, code) if help_button and section == "groups" else ""
    return f'<span class="named-label"><span>{name}</span> <small class="code-tag">{escape(code)}</small>{tip}</span>'


def group_help(glossary: dict, code: str) -> str:
    item = glossary["groups"][code]
    return (f'<button type="button" class="name-info" aria-label="了解{escape(item["name"])}" '
            f'data-value="{escape(item["one_line"])}" data-label="{escape(item["explain"])}">ⓘ</button>')


class PlainText:
    """Render references in the reviewer-owned copy without changing the source document."""

    def __init__(self, glossary: dict) -> None:
        groups, rounds, types = (glossary[key] for key in ("groups", "rounds", "task_types"))
        self.names = {key: item["name"] for section in (groups, rounds, types) for key, item in section.items()}
        self.names.update({"C v1": self.names["Cv1"], "C v2": self.names["C"]})
        self.codes_by_length = sorted(self.names, key=len, reverse=True)
        alternatives = []
        for code in self.codes_by_length:
            suffix = ""
            if code in rounds:
                suffix = r"(?:\s*[·：:]?\s*\d+K\s*[→对]\s*\d+[KM])?"
            elif code in types:
                suffix = rf"(?:\s+{re.escape(types[code]['name'])})?"
            alternatives.append(rf"{re.escape(code)}(?![A-Za-z0-9_]){suffix}")
        self.codes = re.compile(r"(?<![A-Za-z0-9_])(?:" + "|".join(alternatives) + ")")

    def __call__(self, value: str) -> str:
        def named(match: re.Match[str]) -> str:
            return self.names[next(code for code in self.codes_by_length if match[0].startswith(code))]

        value = self.codes.sub(named, value)
        return _WORDING.sub(lambda match: _PLAIN[match[0]], value)

    def encode_source(self, value: str) -> str:
        # Keep content.json intact in the JSON payload while omitting literal legacy labels from the HTML.
        return self.codes.sub(lambda match: f"\\u{ord(match[0][0]):04x}{match[0][1:]}", value)


_PLAIN = {
    "ECC（等效上下文能力）": "小窗口完成大窗口任务的能力",
    "ECC": "小窗口完成大窗口任务的能力",
    "W_small": "小窗口", "W_big": "大窗口",
    "held-out": "未见过的新题", "seed": "随机种子",
    "小窗": "小窗口", "大窗": "大窗口",
    "分层 sweep 归约": "分层筛选全仓检查结果", "分层 sweep": "分层汇总全仓检查结果",
    "sweep": "全仓分头审计", "calc": "精确计算", "ask_region": "请区域专家阅读",
    "delegate": "交给修改工人", "Pi worker": "修改工人 Pi", "AST": "语法树",
    "非劣": "不比对手差", "天花板": "满分", "ACCEPTED": "通过正式验收",
    "冒烟": "试跑", "Git URL": "Git 仓库地址", "CLI": "命令行", "dev": "开发题集",
    "真值": "标准答案", "配对差": "同题成功率差", "pp": " 个百分点",
    "未评分": "没有自动判分（未给测试命令）", "均未评分": "都没有自动判分（未给测试命令）",
    "整仓单次": "一次读完整个仓库",
}
_WORDING = re.compile(r"(?<![A-Za-z0-9_/.-])(?:"
                      + "|".join(map(re.escape, sorted(_PLAIN, key=len, reverse=True)))
                      + r")(?![A-Za-z0-9_]|口)")


def display_content(content: dict, plain: PlainText) -> dict:
    """Change wording only in fields shown to readers. Keep IDs, code links and commands verbatim."""
    displayed = frozenset({
        "intro", "title", "subtitle", "next", "what", "why", "algorithm", "text",
        "caption", "scope", "problem", "limitation", "labels", "goal", "method",
        "acceptance", "dependency", "snapshot",
    })

    def copy(value, field: str = ""):
        if isinstance(value, str) and field in displayed:
            return plain(value)
        if isinstance(value, list):
            return [copy(item, field) for item in value]
        if isinstance(value, dict):
            return {key: copy(item, key) for key, item in value.items()}
        return value

    result = copy(content)
    result["edges"] = [[source, target, *map(plain, caption)] for source, target, *caption in content["edges"]]
    return result
