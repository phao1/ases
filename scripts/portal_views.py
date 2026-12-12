"""Markup for the static technical chapters and the generated design document."""

from __future__ import annotations

from html import escape
from pathlib import PurePosixPath
from urllib.parse import quote

from portal_language import group_help, name_markup, window_phrase


TABS = (
    ("architecture", "架构图"), ("techniques", "关键技术"), ("comparison", "任务对比"),
    ("design", "设计与进展"), ("dashboard", "实验数据"), ("launch", "下发任务"),
)
STATUS = {"done": "已实现", "partial": "部分实现", "todo": "尚未实现"}
VERIFICATION = {"verified": "已有实验证据", "implemented": "已实现，待实验验证", "partial": "部分实现", "todo": "尚未实现"}
DESIGN_SECTIONS = (
    ("overview", "总体设计"), ("metrics", "关键指标"), ("milestones", "已完成里程碑"), ("findings", "结论与局限"), ("next", "下一步计划"),
)
PLAN_FIELDS = (("goal", "目标"), ("method", "做法"), ("acceptance", "验收标准"), ("dependency", "依赖"))
METRIC_FIELDS = (("how", "怎么算"), ("now", "现在"), ("pass", "合格线"), ("goal", "远期目标"))
ICONS = {
    "entry": "M3 12h15m-6-6 6 6-6 6m8-14h1v16h-1",
    "gateway": "M12 3 4 6v5c0 5 3.2 8.8 8 10 4.8-1.2 8-5 8-10V6L12 3Zm-3 9 2 2 4-5",
    "index": "M8 5h12M8 12h12M8 19h12M4 5h.01M4 12h.01M4 19h.01",
    "core": "M9 11h6m-3-3v6M5 5h14v14H5zM12 2v3m0 14v3M2 12h3m14 0h3",
    "exec": "M4 5h16v14H4zM7 9l3 3-3 3m5 0h5",
    "eval": "M5 4h14v16H5zM8 12l2.5 2.5L16 9",
    "aux": "M7 7h10v10M17 7 7 17M5 10v9h9",
    "brand": "m12 3 9 5-9 5-9-5 9-5Zm-9 9 9 5 9-5M3 16l9 5 9-5",
}


def icon(kind: str, css: str = "") -> str:
    return (f'<svg class="{css}" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" aria-hidden="true">'
            f'<path d="{ICONS[kind]}" fill="none" stroke="currentColor" stroke-width="1.55" '
            'stroke-linecap="round" stroke-linejoin="round"/></svg>')


def navigation() -> str:
    buttons = "".join(
        f'<button type="button" role="tab" id="tab-{key}" aria-controls="{key}" '
        f'aria-selected="{str(i == 0).lower()}" tabindex="{0 if i == 0 else -1}">{text}</button>'
        for i, (key, text) in enumerate(TABS)
    )
    return f'<nav class="portal-tabs" aria-label="门户导航"><div role="tablist">{buttons}</div></nav>'


def panel(key: str, body: str) -> str:
    hidden = "" if key == "architecture" else " hidden"
    return f'<section id="{key}" role="tabpanel" aria-labelledby="tab-{key}"{hidden}>{body}</section>'


def architecture(content: dict, glossary: dict) -> str:
    layers, modules = content["layers"], content["modules"]
    bands, directory = [], []
    for layer in layers:
        cards, entries = [], []
        for i, mod in enumerate(modules, 1):
            if mod["layer"] != layer["id"]:
                continue
            title, subtitle = escape(mod["title"]), escape(mod["subtitle"])
            attrs = f'data-module="{mod["id"]}" aria-haspopup="dialog"'
            cards.append(f'<button type="button" class="module-card kind-{mod["kind"]}" {attrs} '
                         f'data-status="{mod["status"]}"><span class="module-top">{icon(mod["kind"])}'
                         f'<small class="module-number">{i:02d}</small></span>'
                         f'<strong>{title}</strong><span class="module-subtitle">{subtitle}</span>'
                         f'<span class="module-implementation">{STATUS[mod["status"]]}</span></button>')
            entries.append(f'<li><button type="button" {attrs}><small>{i:02d}</small> {title}</button></li>')
        title = escape(layer["title"])
        band = (f'<section class="layer-band kind-{layer["id"]}" data-layer="{layer["id"]}">'
                f'<div class="layer-label"><h3>{title}</h3><p>{escape(layer["subtitle"])}</p></div>'
                f'<div class="module-grid">{"".join(cards)}</div></section>')
        if following := layer.get("next"):
            band += f'<div class="band-arrow"><span aria-hidden="true">↓</span>{escape(following)}</div>'
        bands.append(band)
        directory.append(f'<section><h3>{title}</h3><ul>{"".join(entries)}</ul></section>')

    counts = "".join(f'<span class="legend-status" data-status="{key}"><i></i>{label} '
                     f'<b>{sum(mod["status"] == key for mod in modules)}</b></span>'
                     for key, label in STATUS.items())
    titles = {mod["id"]: mod["title"] for mod in modules}
    edges = "".join(f'<path class="module-edge" data-from="{escape(source)}" data-to="{escape(target)}"/>'
                    for source, target, *_ in content["edges"])
    connections = "。".join(f"{titles[source]}指向{titles[target]}" + (f"（{label[0]}）" if label else "")
                           for source, target, *label in content["edges"])
    round_example = glossary["rounds"]["R2"]
    controls = "".join(
        f'<section><h4>{name_markup(glossary, "groups", code)}</h4>'
        f'<p class="group-role">{window_phrase(round_example[group["window"]])}</p>'
        f'<p>{escape(group["one_line"])}</p><p>{escape(group["explain"])}</p>'
        f'{("<p id=b0-unavailable hidden>只能用于代码问答</p>" if code == "B0" else "")}</section>'
        for code in ("B", "B0") for group in (glossary["groups"][code],)
    )
    return f'''
<div class="chapter-title">
  <h2>一个任务如何流经 ASES</h2>
  <p>{escape(content["intro"])}</p>
</div>
<div class="architecture-shell" id="architecture-shell">
  <div class="map-toolbar">
    <label class="module-search">
      <span>搜索模块</span><input id="module-search" type="search" placeholder="名称、工具或代码路径" aria-controls="module-map">
    </label>
    <details class="module-directory" id="module-directory">
      <summary>模块目录</summary><div class="directory-list">{"".join(directory)}</div>
    </details>
    <label class="check-control"><input id="progress-toggle" type="checkbox" role="switch">显示实现进度</label>
    <label class="check-control"><input id="baseline-toggle" type="checkbox" role="switch" aria-controls="baseline-lane">看看对手怎么做</label>
  </div>
  <div class="flow-toolbar">
    <div class="play-controls">
      <select id="flow-mode" aria-label="任务路径">
        <option value="qa">{escape(glossary["task_types"]["T6"]["name"])}</option>
        <option value="edit">{escape(glossary["task_types"]["T3"]["name"])}</option>
      </select>
      <button type="button" class="primary" id="play-task">播放一个任务</button>
    </div>
    <p id="flow-caption" role="status" aria-live="polite">播放 {escape(glossary["groups"]["C"]["name"])} 解题的示例步骤。</p>
  </div>
  <div class="map-layout" id="map-layout">
    <div class="module-map" id="module-map">
      {"".join(bands)}
      <p id="module-empty" class="map-empty" hidden>没有匹配模块</p>
      <svg id="module-edges" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1" role="img" aria-label="模块间的流程">
        <desc>{escape(connections)}</desc>
        <defs><marker id="module-arrow" markerWidth="8" markerHeight="8" refX="8" refY="4"
                      orient="auto" markerUnits="userSpaceOnUse">
          <path d="M0 0L8 4L0 8Z" fill="currentColor"/></marker></defs>
        {edges}
      </svg>
      <svg id="flow-wire" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1" aria-hidden="true" hidden="">
        <defs><marker id="wire-arrow" markerWidth="7" markerHeight="7" refX="6" refY="3.5" orient="auto">
          <path d="M0 0L7 3.5L0 7Z" fill="currentColor"/></marker></defs>
        <path id="wire-path" fill="none" marker-end="url(#wire-arrow)"/>
        <circle id="wire-dot" r="5"/>
      </svg>
    </div>
    <aside class="baseline-lane" id="baseline-lane" aria-label="对手怎么做" hidden>
      <h3>对手怎么做</h3>
      <p>{name_markup(glossary, "rounds", "R2")}</p>
      {controls}
    </aside>
  </div>
  <ol class="flow-steps" id="flow-steps" aria-label="示例任务步骤"></ol>
  <div class="map-footer" aria-label="模块实现状态">
    <span id="module-count" role="status">{len(modules)} 个模块</span><div>{counts}</div>
  </div>
</div>'''


def technique_diagram(technique: dict) -> str:
    info = technique["diagram"]
    labels = info["labels"]
    if info["kind"] == "flow":
        slot = max(114, 12 * max(map(len, labels)) + 30)
        width = len(labels) * slot
        shapes = []
        for i, label in enumerate(labels):
            x, box = 6 + slot * i, slot - 18
            shapes.append(f'<path class="tech-node" d="M{x} 15h{box}v36h-{box}z"/>'
                          f'<text x="{x + box / 2}" y="33" font-size="12" text-anchor="middle">{escape(label)}</text>')
            if i < len(labels) - 1:
                shapes.append(f'<path class="tech-arrow" d="M{x + box + 3} 33h12m-4-4 4 4-4 4"/>')
        visual = "".join(shapes)
    else:
        start = max(64, 12 * max(map(len, labels)) + 18)
        width = start + 272
        rows = []
        for index, (label, value, total) in enumerate(zip(labels, info["values"], info["totals"], strict=True)):
            y = 22 + index * 24
            end = start + (value / total) * 211
            rows.append(f'<text x="{start - 12}" y="{y}" font-size="12" text-anchor="end">{escape(label)}</text>'
                        f'<path class="tech-track" d="M{start} {y}H{start + 211}"/>'
                        f'<path class="tech-bar" d="M{start} {y}H{end:.2f}"/>'
                        f'<text x="{start + 225}" y="{y}" font-size="12" text-anchor="start">{value}/{total}</text>')
        visual = "".join(rows)
    caption = escape(info["caption"])
    return (f'<svg class="tech-svg" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} 67" '
            f'role="img" aria-label="{caption}">{visual}</svg>')


def techniques(content: dict, showcase: dict) -> str:
    cards, support = [], []
    for tech in content["techniques"]:
        target = support if tech.get("role") == "foundation" else cards
        verified = VERIFICATION[tech["verification"]]
        target.append(
            f'<button type="button" class="tech-card card" data-technique="{tech["id"]}" aria-haspopup="dialog">'
            f'<span class="verification {tech["verification"]}">{verified}</span>'
            f'<strong>{escape(tech["title"])}</strong><span class="tech-sub">{escape(tech["subtitle"])}</span>'
            f'{technique_diagram(tech)}<small>{escape(tech["diagram"]["caption"])}</small></button>'
        )
    questions = content.get("questions", [])
    rows = []
    for q in questions:
        cells = "".join(
            f'<td class="{"hit" if q["id"] in tech.get("questions", []) else ""}">'
            f'{"●" if q["id"] in tech.get("questions", []) else ""}</td>' for tech in content["techniques"])
        rows.append(f'<tr><th scope="row"><span class="q-no">{q["id"]}</span>{escape(q["text"])}</th>{cells}</tr>')
    head = "".join(f'<th scope="col">{"支撑点：" if tech.get("role") == "foundation" else ""}{escape(tech["title"])}</th>'
                   for tech in content["techniques"])
    matrix = (f'<details class="card question-matrix" open><summary>研究问题与关键技术的对应</summary>'
              f'<div class="matrix-scroll"><table><thead><tr><th scope="col">研究问题</th>{head}</tr></thead>'
              f'<tbody>{"".join(rows)}</tbody></table></div></details>') if questions else ""
    return ('<div class="chapter-title"><h2>关键技术</h2>'
            '<p>ASES 是一套 harness（模型外面的系统软件）：不改模型、不改推理引擎，只靠组织多个有限的上下文窗口，'
            f'做到单个大窗口能做的事。下面 {len(cards)} 项是它的关键技术，适用于代码、文档、需求等各类研发知识；'
            '代码仓是第一个落地场景。每项都标明了实验证据和尚未完成的部分。</p></div>'
            f'<div class="tech-grid">{"".join(cards)}</div>'
            + (('<h3 class="support-title">支撑点</h3><p class="support-note">不算关键技术，但所有结论都建立在它之上：'
                '每次调用都不超窗口、可审计，比较规则事先锁定。</p>'
                f'<div class="tech-grid support-grid">{"".join(support)}</div>') if support else "")
            + matrix
            + f'<section class="section showcase" id="technique-showcase" aria-labelledby="showcase-title">'
            f'<h3 id="showcase-title">{escape(showcase["title"])}</h3>'
            f'<p class="section-intro">{escape(showcase["intro"])}</p>'
            f'<div id="showcase-picker" role="group" aria-label="{escape(showcase["picker"])}"></div>'
            '<div id="showcase-case"></div></section>')


def repository_link(path: str, label: str) -> str:
    href = "../../" + quote(path, safe="/#")
    return f'<a href="{escape(href)}" data-repo-file="{escape(path)}">{escape(label)}</a>'


def evidence_links(item: dict) -> str:
    return '<p class="source-links">' + " · ".join(repository_link(ref["ref"], ref["text"])
                                                  for ref in item["evidence"]) + '</p>'


def design_html(chapter: dict, glossary: dict) -> str:
    sections = []
    for key, title in DESIGN_SECTIONS:
        items = []
        for item in chapter[key]:
            if key in {"next", "metrics"}:
                fields = PLAN_FIELDS if key == "next" else METRIC_FIELDS
                detail = '<dl>' + "".join(f"<dt>{label}</dt><dd>{escape(item[field])}</dd>"
                                          for field, label in fields) + '</dl>'
            else:
                detail = f'<p>{escape(item["text"])}</p>'
            if commands := item.get("commands"):
                detail += '<pre><code>' + escape("\n".join(commands)) + '</code></pre>'
            star = item.get("north_star") is True
            badge = '<span class="north-star-badge">北极星</span>' if star else ""
            items.append(f'<article class="card design-card{" north-star" if star else ""}"><h4>{badge}'
                         f'{escape(item["title"])}</h4>{detail}{evidence_links(item)}</article>')
        notes = ""
        if key == "metrics" and chapter.get("metric_notes"):
            notes = ('<ul class="snapshot-notes metric-notes">'
                     + "".join(f"<li>{escape(note)}</li>" for note in chapter["metric_notes"]) + "</ul>")
        sections.append(f'<section class="design-section"><h3>{title}</h3><div class="design-{key}">'
                        f'{"".join(items)}</div>{notes}</section>')
    notes = "".join(f"<li>{escape(note)}</li>" for note in chapter["snapshot"])
    return (f'<div class="chapter-title"><h2>{escape(chapter["title"])}</h2>'
            f'<p>{repository_link("docs/08-ASES总体设计与路线.md", "阅读设计原文")}</p></div>'
            + "".join(sections)
            + f'<section class="design-section"><h3>页面收录的数据</h3><ul class="snapshot-notes">{notes}</ul></section>'
            + glossary_html(glossary))


def glossary_html(glossary: dict) -> str:
    items = "".join(f'<div><dt>{escape(term)}</dt><dd>{escape(meaning)}</dd></div>'
                    for term, meaning in glossary["terms"].items())
    return ('<section class="design-section glossary-section" id="glossary-section" tabindex="-1" '
            f'aria-labelledby="glossary-title"><h3 id="glossary-title">术语表</h3><dl>{items}</dl></section>')


def techniques_markdown(content: dict) -> list[str]:
    """The key-technique chapter of docs/08, from the same content.json entries as the portal tab."""
    questions = {q["id"]: q["text"] for q in content.get("questions", [])}
    lines = ["", "## 研究问题", "", *(f"{qid}. {text}" for qid, text in questions.items()),
             "", "## 关键技术（harness 层）", "",
             "ASES 不改模型、不改推理引擎，只在模型外面组织多个有限的上下文窗口。以下 7 项关键技术适用于代码、文档、需求等各类研发知识，代码仓是第一个落地场景；最后一项是支撑点（评测方法），不算关键技术。",
             "", "| # | 关键技术 | 状态 | 回答的研究问题 |", "|---|---|---|---|"]
    for i, tech in enumerate(content["techniques"], 1):
        qs = "、".join(str(q) for q in tech.get("questions", []))
        title = ("支撑点：" if tech.get("role") == "foundation" else "") + tech["title"]
        lines.append(f'| {i} | {title} | {VERIFICATION[tech["verification"]]} | {qs} |')
    for i, tech in enumerate(content["techniques"], 1):
        lines.extend(("", f'### {i}. {tech["title"]}：{tech["subtitle"]}', "",
                      f'**状态**：{tech["scope"]}', "",
                      f'**问题**：{tech["problem"]}', "", "**做法**：", "",
                      *(f"{n}. {step}" for n, step in enumerate(tech["algorithm"], 1)), "",
                      f'**为什么这么做**：{tech["why"]}', "", f'**局限**：{tech["limitation"]}', "",
                      "**已完成**：" + "；".join(tech.get("done", [])), "",
                      "**还缺**：" + "；".join(tech.get("gaps", []))))
        if tech.get("borrowed"):
            lines.extend(("", "**借鉴了什么**：", "", *(f"- {item}" for item in tech["borrowed"])))
        if tech.get("related"):
            lines.extend(("", "**和相关工作的区别**：", "",
                          *(f'- {rel["work"]}：{rel["difference"]}' for rel in tech["related"])))
        if tech.get("expected"):
            lines.extend(("", "**期待达到的效果**：", "", *(f"- {item}" for item in tech["expected"])))
    return lines


def design_markdown(chapter: dict, content: dict | None = None) -> str:
    lines = [f'# {chapter["title"]}', "", "<!-- 由 scripts/build_portal.py 从 docs/portal/content.json 生成。 -->"]
    if content is not None:
        lines.extend(techniques_markdown(content))
    for key, title in DESIGN_SECTIONS:
        lines.extend(("", f"## {title}"))
        for item in chapter[key]:
            lines.extend(("", f'### {item["title"]}', ""))
            if key in {"next", "metrics"}:
                fields = PLAN_FIELDS if key == "next" else METRIC_FIELDS
                if item.get("north_star") is True:
                    lines.extend(("**北极星指标**", ""))
                lines.extend(f'- **{label}**　{item[field]}' for field, label in fields)
            else:
                lines.append(item["text"])
            if commands := item.get("commands"):
                lines.extend(("", "```sh", *commands, "```"))
            links = []
            for evidence in item["evidence"]:
                path = PurePosixPath(evidence["ref"])
                href = path.relative_to("docs") if path.is_relative_to("docs") else PurePosixPath("..") / path
                links.append(f'[{evidence["text"]}]({quote(href.as_posix())})')
            lines.extend(("", " · ".join(links)))
        if key == "metrics" and chapter.get("metric_notes"):
            lines.extend(("", *(f"- {note}" for note in chapter["metric_notes"])))
    lines.extend(("", "## 门户快照", "", *(f"- {note}" for note in chapter["snapshot"]), ""))
    return "\n".join(lines)


CALL_KEY = """
  <div class="call-key" aria-label="调用用量图例">
    <span><i class="key-window"></i>本组窗口上限</span>
    <span><i class="key-small"></i>小窗口上限</span><span>各图用同一刻度，柱高表示这次调用的输入加输出。</span>
  </div>
""".strip("\n")

COMPARISON = f"""
<div class="chapter-title">
  <h2>任务对比</h2>
  <p>先看两个窗口相差多少，再看各组的答题效果、用量和花费。</p>
</div>
<fieldset id="round-picker" class="round-picker">
  <legend>选择一轮</legend><div id="round-cards"></div>
</fieldset>
<label id="launched-picker-label" class="job-picker" hidden>选择你发起的任务<select id="launched-picker"></select></label>
<section id="window-scale" class="card window-scale" aria-labelledby="window-scale-title" hidden>
  <h3 id="window-scale-title">一次能读多少</h3>
  <div id="scale-bars"></div><p id="scale-caption" class="note"></p>
</section>
<section id="round-overview" class="compare-section" aria-labelledby="overview-title" hidden>
  <div class="overview-head"><h3 id="overview-title">本轮总览</h3>
    <label class="check-control" id="legacy-field" hidden><input type="checkbox" id="legacy-toggle">显示旧版</label>
  </div>
  <p id="overview-summary" class="case-takeaway" hidden></p>
  <div id="overview-verdicts" class="overview-verdicts" hidden></div>
  <div id="overview-groups" class="comparison-groups"></div>
  <details id="overview-extra" class="case-disclosure" hidden>
    <summary>看看同样用小窗口的其他做法</summary><div class="comparison-groups"></div>
  </details>
  <div id="overview-legacy" class="comparison-groups" hidden></div>
  <p id="overview-meter-note" class="note" hidden>用量条上的短线标出小窗口上限。</p>
</section>
<section class="compare-section" aria-labelledby="case-title">
  <h3 id="case-title">逐题对比</h3>
  <div class="compare-controls" id="case-controls">
    <label>选择题目<select id="case-picker"></select></label>
    <label id="repeat-field" hidden>第几次做这道题<select id="repeat-picker"></select></label>
  </div>
  <div id="case-browser" hidden>
    <details id="case-prompt" class="card case-disclosure"><summary>题目</summary><pre></pre></details>
    <div id="case-truth" class="card case-truth"></div>
    <p id="case-takeaway" class="case-takeaway"></p>
    <div id="case-report-details" hidden></div>
    <div id="primary-groups" class="comparison-groups"></div>
    <details id="extra-groups" class="case-disclosure"><summary>看看同样用小窗口的其他做法</summary>
      <div class="comparison-groups"></div></details>
    <div id="legacy-groups" class="comparison-groups" hidden></div>
    <section class="compare-section" id="call-replay" aria-labelledby="replay-title">
      <h3 id="replay-title">调用回放</h3>
      <div id="replay-player" class="card replay-player" hidden>
        <div class="replay-toolbar">
          <div class="replay-buttons">
            <button type="button" id="replay-previous" aria-label="上一步">◀</button>
            <button type="button" id="replay-next" aria-label="下一步">▶</button>
            <button type="button" id="replay-play">自动播放</button>
          </div>
          <label>各组同步方式<select id="replay-mode">
            <option value="index">按调用次数</option><option value="time">按经过的时间</option>
          </select></label>
        </div>
        <label class="replay-range"><span id="replay-position"></span><input type="range" id="replay-slider" aria-label="回放位置"></label>
        <p class="note" id="replay-time-note" hidden>从各组开始运行时计时。没有开始时间的组从第一次调用计时。</p>
      </div>
      {CALL_KEY}
      <div id="replay-groups" class="comparison-groups"></div>
      <details id="replay-extra" class="case-disclosure" hidden><summary>回放其他小窗口做法</summary>
        <div class="comparison-groups"></div></details>
      <div id="replay-legacy" class="comparison-groups" hidden></div>
    </section>
    <section class="trace-section" aria-labelledby="trace-title">
      <h3 id="trace-title">编排器的操作记录</h3>
      <p class="note">下面是编排器每一步选择的动作。它和上面的调用回放不是一一对应的：请区域专家、交给修改工人等动作会触发额外的调用。</p>
      <div id="case-trace" class="comparison-groups"></div>
    </section>
  </div>
  <p class="empty" id="comparison-empty" role="status">数据未在本机生成</p>
  <p class="note" id="comparison-export" hidden>为控制文件大小，页面省略了部分调用、操作记录、文字或题目。</p>
</section>
"""


def batch_launch(glossary: dict) -> str:
    groups = []
    for code in ("C", "B", "B0", "A", "C1", "R"):
        item = glossary["groups"][code]
        disabled = "checked disabled" if code == "C" else ""
        groups.append(
            f'<div class="launch-group"><label><input type="checkbox" name="groups" value="{code}" '
            f'aria-describedby="batch-hint-{code}" {disabled}><span>{escape(item["name"])}</span></label>'
            f'<p>{escape(item["portal_line"])}</p><small id="batch-hint-{code}"></small></div>'
        )
    return f"""
<form id="batch-form" class="card launch-form">
  <fieldset class="launch-groups"><legend>评测集</legend><div id="batch-suites" class="launch-group-grid"></div></fieldset>
  <fieldset class="launch-groups"><legend>跑多少</legend><div class="launch-choice-row">
    <label><input type="radio" name="amount" value="3" checked> 先试 3 题</label>
    <label><input type="radio" name="amount" value="10"> 10 题</label>
    <label><input type="radio" name="amount" value="all"> 全部</label>
  </div></fieldset>
  <div class="launch-fields">
    <label>模型配置文件<select name="model_config" required></select></label>
    <label>模型<select name="model_profile" required></select></label>
    <div class="launch-wide launch-actions"><button type="button" id="batch-model-test">测一下</button>
    <button type="button" data-configure-model hidden>配置连接</button></div>
    <div id="batch-model-result" class="launch-wide" role="status" hidden></div>
    <label class="launch-wide">内核<select name="kernel" required></select></label>
    <ul class="launch-wide launch-hints" id="batch-kernel-hints" hidden></ul>
  </div>
  <fieldset class="launch-groups"><legend>对照组</legend><div class="launch-group-grid">{"".join(groups)}</div></fieldset>
  <div class="launch-fields">
    <label class="launch-wide">窗口<select name="window_preset" aria-describedby="batch-window-hint">
      <option value="100000,200000">100K 对 200K</option>
      <option value="200000,1000000">200K 对 1M</option>
      <option value="custom">自定义</option>
    </select></label>
    <p class="launch-wide note" id="batch-window-hint"></p>
    <label data-batch-custom hidden>小窗口（token）<input name="small_window" type="number" min="1" required disabled></label>
    <label data-batch-custom hidden>大窗口（token）<input name="big_window" type="number" min="1" required disabled></label>
  </div>
  <details class="launch-advanced">
    <summary>更多设置</summary>
    <div class="launch-fields">
      <label>同时运行几次<input name="concurrency" type="number" min="1" value="2" required></label>
      <label>每题跑几遍<input name="reps" type="number" min="1" value="1" required></label>
      <p class="launch-wide note" id="batch-machine"></p>
      <fieldset class="launch-groups launch-wide"><legend>ASES 的做法开关</legend><div id="batch-techniques" class="launch-fields"></div></fieldset>
      <label>隔离<select name="isolation">
        <option value="auto">自动选择</option><option value="bwrap">使用系统隔离</option><option value="none">无隔离</option>
      </select></label>
    </div>
  </details>
  <div class="launch-fields" data-batch-price hidden>
    <label>最多花多少（美元）<input name="budget_usd" type="number" min="0" step="any" value="1" disabled required></label>
    <label class="check-control launch-wide"><input type="checkbox" name="confirm_cost" disabled>确认费用上限</label>
  </div>
  <p id="batch-summary" role="status"></p>
  <p id="batch-time" class="note" hidden>耗时随模型和题目而变，完成几次后会显示预计剩余时间。</p>
  <div class="launch-actions"><button type="submit" id="batch-start" class="primary" disabled>开始运行</button></div>
  <p id="batch-error" class="launch-error" role="alert" hidden></p>
</form>
"""


def batch_job() -> str:
    return """
<section id="batch-job" aria-labelledby="batch-job-title" hidden>
  <div class="launch-job-head">
    <div><h3 id="batch-job-title"></h3><p id="batch-job-status" role="status"></p></div>
    <button type="button" id="batch-cancel" hidden>取消任务</button>
    <button type="button" id="batch-resume" hidden>继续剩余题目</button>
    <button type="button" id="batch-retry" hidden>重试运行故障</button>
  </div>
  <p id="batch-job-error" class="launch-error" role="alert" hidden></p>
  <p id="batch-job-techniques" hidden></p>
  <p id="batch-counters"></p>
  <div id="batch-lanes" class="launch-group-grid"></div>
  <section class="card batch-section" aria-labelledby="batch-active-title">
    <h4 id="batch-active-title">正在跑的题</h4><div id="batch-active"></div>
  </section>
  <section class="card batch-section" aria-labelledby="batch-results-title">
    <h4 id="batch-results-title">逐题结果</h4><p id="batch-result-detail" role="status"></p>
    <div id="batch-matrix" class="table-wrap batch-tables" role="region" aria-label="逐题结果表" tabindex="0"></div>
  </section>
  <section class="card batch-section" aria-labelledby="batch-report-title">
    <div class="launch-actions"><h4 id="batch-report-title">对比报告</h4>
      <a id="batch-report-link" download="批量任务报告.md">下载报告</a>
      <a id="batch-export-link">下载结果压缩包</a>
    </div>
    <div id="batch-report"></div>
  </section>
</section>
"""


def eval_platform_form() -> str:
    return """
    <section id="launch-platform-eval" class="card launch-form no-terms" aria-label="公司评测集任务设置" hidden>
      <div class="eval-form-head"><h3>公司评测平台</h3><p id="eval-platform-status" role="status"></p></div>
      <form id="eval-platform-form" class="launch-form" hidden>
        <fieldset class="segmented no-terms" id="eval-goal">
          <legend>这次要做什么</legend>
          <label><input type="radio" name="goal" value="run" checked> 跑一次看成绩</label>
          <label><input type="radio" name="goal" value="compare"> 比较各项能力的作用</label>
        </fieldset>
        <div class="launch-fields eval-main-fields">
          <label><span>评测集</span><select name="eval_set" required></select></label>
          <label><span>题目</span><select name="task_choice"></select></label>
          <label><span>大模型</span><select name="model_choice"></select></label>
          <label><span>每题做几轮</span><input type="number" name="repeats" value="1" min="1" max="10" step="1" required></label>
          <label class="launch-wide" id="eval-manual-tasks" hidden><span>题目编号</span>
            <input name="tasks" autocomplete="off" placeholder="多个编号用逗号分隔" disabled>
          </label>
          <label class="launch-wide" id="eval-manual-model" hidden><span>大模型名称</span>
            <input name="model" autocomplete="off" disabled>
          </label>
        </div>
        <div id="eval-arms" class="eval-arms" hidden>
          <div class="eval-arms-head">
            <div><h4>比较哪几种方案</h4><p class="note">打勾的能力会打开。第一行是对照，其余方案都和它比。</p></div>
            <div class="eval-presets" role="group" aria-label="常用方案">
              <button type="button" data-preset="ends">全开和全关</button>
              <button type="button" data-preset="off">逐项关掉</button>
              <button type="button" data-preset="on">逐项打开</button>
            </div>
          </div>
          <div class="table-scroll" id="eval-arms-table"></div>
          <div class="eval-arms-add">
            <button type="button" id="eval-arm-add">＋ 加一种方案</button>
            <label id="eval-arm-program"><span>＋ 加平台上已有的程序</span>
              <select id="eval-arm-version" aria-label="加平台上已有的程序"></select></label>
          </div>
        </div>
        <div class="eval-start-row">
          <button type="submit" class="primary" id="eval-start" disabled>开始评测 ASES</button>
          <p class="note" id="eval-start-hint">会自动打包当前代码，上传到平台，然后开始评测。</p>
        </div>
        <p id="eval-submit-error" class="launch-error" role="alert" hidden></p>
        <details class="launch-advanced" id="eval-more">
          <summary>更多选项</summary>
          <fieldset class="launch-groups" id="eval-program-choice"><legend>评测谁</legend><div class="launch-choice-row">
            <label><input type="radio" name="program" value="ases" checked> ASES</label>
            <label><input type="radio" name="program" value="platform"> 平台上已有的程序（做对比用）</label>
          </div></fieldset>
          <div class="launch-fields eval-fields">
            <label id="eval-engine-field" hidden><span>程序类型</span><select name="agent_engine" required disabled>
              <option value="opencode">OpenCode</option>
              <option value="claude-code">Claude Code</option>
            </select></label>
            <label id="eval-program-field" hidden><span>程序版本</span><select name="version" required disabled aria-describedby="eval-version-hint"></select>
              <span class="note" id="eval-version-hint" hidden>平台还没有登记这种程序。</span>
            </label>
            <label><span>平台记录分组（new / baseline）</span><select name="variant"><option value="new">新方案（new）</option>
              <option value="baseline">对照（baseline）</option></select></label>
            <label><span>运行标签（可选）</span><input name="label" autocomplete="off"></label>
            <label class="check-control"><input type="checkbox" name="start_judge" checked> 自动判题</label>
          </div>
          <div class="launch-actions"><button type="button" id="eval-load-catalog">刷新评测集和模型</button></div>
        </details>
      </form>
      <details class="launch-advanced" id="eval-connection" hidden>
        <summary>连接设置</summary>
        <p class="note" id="eval-connection-source" hidden></p>
        <form id="eval-connection-form" class="launch-form" method="post">
          <div class="launch-fields">
            <label class="launch-wide"><span>平台地址（打开评测平台，把浏览器地址栏里的地址粘贴过来）</span>
              <input name="base_url" type="url" placeholder="https://你们的评测平台/eval" required></label>
          </div>
          <details class="launch-advanced" id="eval-connection-auth">
            <summary>平台要求登录时再填</summary>
            <div class="launch-fields eval-fields">
              <label><span>鉴权方式</span><select name="auth">
                <option value="none">无</option><option value="bearer">Bearer token</option><option value="cookie">Cookie</option>
              </select></label>
              <label><span>凭据</span><input name="credential" type="password" autocomplete="new-password" disabled></label>
              <label class="launch-wide"><span>CA 证书文件路径（可选）</span><input name="ca_file" type="text" autocomplete="off"></label>
            </div>
          </details>
          <div class="launch-actions">
            <button type="submit" class="primary" id="eval-save-connection">保存并连接</button>
            <button type="button" id="eval-test-connection">测试连接</button>
          </div>
          <p id="eval-connection-feedback" class="note" role="status" hidden></p>
          <ul id="eval-connection-steps" class="eval-checks" aria-label="连接测试结果" aria-live="polite" hidden></ul>
        </form>
      </details>
    </section>
"""


def launch(glossary: dict) -> str:
    round_example = glossary["rounds"]["R2"]
    groups = []
    for code in ("C", "B", "B0", "A", "C1"):
        item = glossary["groups"][code]
        window = item["window"]
        attrs = {"C": "checked disabled", "B": "checked", "B0": 'disabled aria-describedby="launch-b0-hint"'}
        hint = '<small id="launch-b0-hint">只能用于代码问答</small>' if code == "B0" else ""
        groups.append(
            f'<div class="launch-group"><div><label><input type="checkbox" name="groups" value="{code}" '
            f'{attrs.get(code, "")}>{name_markup(glossary, "groups", code, help_button=False)}</label>'
            f'{group_help(glossary, code)}</div>'
            f'<span data-launch-window="{window}">{window_phrase(round_example[window])}</span>'
            f'<p>{escape(item["portal_line"])}</p>{hint}</div>'
        )
    return f"""
<div class="chapter-title"><h2>下发任务</h2></div>
<div class="card launch-placeholder" id="launch-placeholder">
  <h3>需要本地运行服务</h3>
  <p>在本机门户选一套评测集或填写自己的任务。运行中可以看进度和逐题结果。</p>
  <div class="launch-preview" role="group" aria-label="界面示意">
    <p class="launch-preview-caption">界面示意</p>
    <div class="launch-choice-row"><strong>{escape(glossary["suites"]["s0"]["name"])}</strong><span>先试 3 题</span></div>
    <label>{escape(glossary["groups"]["C"]["name"])} · 已完成 2 / 3 <progress value="2" max="3"></progress></label>
    <label>{escape(glossary["groups"]["B"]["name"])} · 已完成 1 / 3 <progress value="1" max="3"></progress></label>
  </div>
  <p>在 ASES 仓库根目录运行 <code>.venv/bin/python -m ases portal serve</code>。</p>
  <p><a href="http://127.0.0.1:8765/#launch">打开本地门户</a></p>
  <button type="button" data-open-tab="comparison">查看已完成的任务对比</button>
</div>
<div id="launch-app" class="launch-layout" hidden>
  <div class="launch-main">
    <p id="launch-connection" class="note" role="status">正在连接本地服务</p>
    <button type="button" id="launch-back" class="link-button" hidden>← 新建任务</button>
    <div id="launch-new">
    <fieldset class="segmented no-terms" aria-label="任务方式">
      <label><input type="radio" name="launch-mode" value="batch" checked aria-controls="batch-form"> 跑一套评测集</label>
      <label><input type="radio" name="launch-mode" value="compare" aria-controls="launch-form"> 跑一个自己的任务</label>
    </fieldset>
    <fieldset id="batch-source" class="segmented no-terms">
      <legend>评测集来源</legend>
      <label><input type="radio" name="suite-source" value="experiment" checked> 本轮实验</label>
      <label><input type="radio" name="suite-source" value="local"> ASES 本机评测集</label>
      <label><input type="radio" name="suite-source" value="eval-platform"> 公司评测平台</label>
    </fieldset>
    <section id="experiment-builder" class="card no-terms" aria-label="本轮实验" hidden>
      <header>
        <div><h3 id="experiment-title">最小联调</h3><p id="experiment-total"></p></div>
        <button type="button" id="experiment-start" class="primary" disabled>启动任务</button>
      </header>
      <p id="experiment-status" role="status"></p>
      <div id="experiment-preview" hidden></div>
      <details id="experiment-adjust"><summary>调整实验方案</summary>
      <fieldset id="experiment-controls" disabled>
        <div class="experiment-choices">
          <label>实验方案<select id="experiment-recipe"></select></label>
          <label hidden>复测能力<select id="experiment-focus"></select></label>
          <label>平台评测集<select id="experiment-suite"></select></label>
          <label>各组共用模型<select id="experiment-model"></select></label>
          <label hidden>网关模型 ID<input type="text" id="experiment-custom" placeholder="myai/…" autocomplete="off"></label>
        </div>
        <label class="experiment-check" hidden><input type="checkbox" id="experiment-capacity">
          <span id="experiment-capacity-label"></span></label>
        <div id="experiment-analysis">
          <label class="experiment-check"><input type="checkbox" id="experiment-inferhub" checked>
            用本机 InferHub 分析失败证据</label>
          <details id="experiment-model-settings"><summary>分析模型</summary>
            <label>模型 ID<input id="experiment-analyst" type="text" maxlength="256" placeholder="留空使用本机模型列表第一项"></label>
            <p>本机 127.0.0.1:8787 接收筛选后的证据摘要。连接失败时仍生成规则报告。</p>
          </details>
        </div>
      </fieldset>
      </details>
      <details class="experiment-targets"><summary>六项指标与合格线</summary><dl id="experiment-targets"></dl></details>
      <footer>
        <button id="experiment-reload" type="button" class="link-button">刷新平台资源</button>
        <button id="experiment-settings" type="button" class="link-button">平台连接</button>
      </footer>
    </section>
    <div class="card launch-first-run" id="launch-first-run" hidden>
      <h3>添加公司模型</h3>
      <p>点「配置连接」，填入代理地址、鉴权方式和模型信息，再保存并自检。</p>
    </div>
    <details class="card launch-form launch-advanced" id="launch-model-editor" hidden>
      <summary>配置模型连接</summary>
      <div class="launch-fields">
        <label>Profile 名称<input name="connection_name" placeholder="例如 inferhub" autocomplete="off"></label>
        <label>接口地址<input name="connection_url" placeholder="http://127.0.0.1:8787" autocomplete="off"></label>
        <label>模型 ID<input name="connection_model" list="launch-discovered-models" autocomplete="off"></label>
        <datalist id="launch-discovered-models"></datalist>
        <label>上下文窗口（token）<input name="connection_window" inputmode="numeric"></label>
        <label>鉴权方式<select name="connection_auth">
          <option value="none">无需密钥</option>
          <option value="key">输入 API Key</option>
          <option value="env">从环境变量读取</option>
          <option value="file" disabled>保留已配置的密钥文件</option>
        </select></label>
        <label id="launch-connection-key" hidden>API Key<input name="connection_key" type="password" autocomplete="new-password"></label>
        <label id="launch-connection-key-env" hidden>密钥环境变量名<input name="connection_key_env" placeholder="例如 INFERHUB_API_KEY" autocomplete="off"></label>
        <div class="launch-wide launch-choice-row">
          <label><input type="checkbox" name="connection_stream">要求 SSE 流式</label>
          <label><input type="checkbox" name="connection_shared">同时更新使用原地址的本地 Profile</label>
        </div>
        <div class="launch-wide launch-actions">
          <button type="button" id="launch-read-model">载入所选 Profile</button>
          <button type="button" id="launch-find-models">读取模型列表</button>
          <button type="button" id="launch-import-models" hidden>导入全部模型</button>
          <button type="button" id="launch-save-model">保存到本地配置</button>
        </div>
        <p id="launch-model-editor-status" class="launch-wide note" role="status" hidden></p>
      </div>
    </details>
{batch_launch(glossary).strip()}
    <form id="launch-form" class="card launch-form" hidden>
      <h3>发起对比任务</h3>
      <div class="launch-fields">
        <label>代码仓库<input name="repo" required placeholder="本地路径或 Git 仓库地址" autocomplete="off"></label>
        <label>代码版本（可选）<input name="ref" placeholder="分支、标签或提交" autocomplete="off"></label>
        <label>任务类型<select name="mode">
          <option value="edit">{escape(glossary["task_types"]["U1"]["name"])}</option>
          <option value="qa">{escape(glossary["task_types"]["U2"]["name"])}</option>
        </select></label>
        <label id="launch-answer-format" hidden>答复格式（可选）<input name="answer_format"></label>
        <label class="launch-wide">需求或问题描述<textarea name="prompt" rows="5" required></textarea></label>
      </div>
      <fieldset class="launch-groups">
        <legend>运行配置</legend>
        <div class="launch-fields">
          <label>Harness（执行内核）<select name="kernel" required></select></label>
          <label>模型配置文件<select name="model_config" required aria-describedby="launch-model-config-hint"></select></label>
          <label>模型 Profile<select name="model_profile" required></select></label>
          <div class="launch-model-action launch-actions"><button type="button" id="launch-model-test" disabled>测一下</button>
          <button type="button" data-configure-model hidden>配置连接</button></div>
          <p class="launch-wide note" id="launch-model-config-hint" hidden></p>
          <ul class="launch-wide launch-hints" id="launch-kernel-hints" hidden></ul>
          <div class="launch-wide" id="launch-model-result" role="status" hidden></div>
        </div>
      </fieldset>
      <fieldset class="launch-groups"><legend>要比较的做法</legend>
        <div class="launch-group-grid">{"".join(groups)}</div>
      </fieldset>
      <div class="launch-fields launch-numbers">
        <label>小窗口（token）<input name="small_window" required type="number" min="1" value="{round_example['small']}"></label>
        <label>大窗口（token）<input name="big_window" required type="number" min="1" value="{round_example['big']}"></label>
        <label id="launch-price">最多花多少（美元）<input name="budget_usd" required type="number" min="0" step="any" value="1"></label>
        <label class="launch-wide">测试命令（可选）<input name="test_command" placeholder="例如 python -m pytest -q" autocomplete="off"></label>
      </div>
      <label class="check-control" id="launch-confirm-control"><input type="checkbox" id="launch-confirm"><span id="launch-confirm-label"></span></label>
      <p id="launch-free-hint" class="note" hidden></p>
      <div class="launch-actions">
        <button type="button" id="launch-estimate-button">估算费用</button>
        <button type="submit" class="primary" id="launch-start-button" disabled>开始对比</button>
      </div>
      <div id="launch-estimate" role="status"></div>
      <p id="launch-error" class="launch-error" role="alert" hidden></p>
    </form>
{eval_platform_form().strip()}
    </div>
    <section id="eval-job" class="eval-job no-terms" aria-labelledby="eval-job-title" hidden>
      <div class="card eval-head">
        <button type="button" id="eval-job-parent" class="link-button" hidden>← 回到方案对比</button>
        <div class="eval-head-top">
          <h3 id="eval-job-title">公司评测任务</h3><span id="eval-job-status" class="pill" role="status"></span>
          <div class="eval-head-actions">
            <button type="button" id="eval-job-stop" hidden>停止</button>
            <a id="eval-job-report" class="button-link" download="eval-results.json" hidden>下载结果</a>
          </div>
        </div>
        <p id="eval-job-meta" class="eval-meta"></p>
        <p id="eval-job-error" class="launch-error" role="alert" hidden></p>
        <ol id="eval-job-progress" class="eval-steps" aria-label="评测进度" hidden></ol>
        <div id="eval-job-tiles" class="eval-tiles"></div>
      </div>
      <div id="eval-job-rounds" class="eval-body"></div>
    </section>
{batch_job().strip()}
    <section id="launch-job" aria-labelledby="launch-job-title" hidden>
      <div class="launch-job-head">
        <div><h3 id="launch-job-title"></h3><p id="launch-job-status" role="status"></p></div>
        <button type="button" id="launch-cancel" hidden>取消任务</button>
        <a id="launch-report-link" download="对比报告.md" hidden>下载完整报告</a>
      </div>
      <p id="launch-job-error" class="launch-error" role="alert" hidden></p>
      <div class="card run-meter launch-budget"><span id="launch-cost"></span>
        <meter id="launch-cost-meter" min="0" aria-label="已用费用"></meter></div>
      <div id="launch-outcome" hidden></div>
      {CALL_KEY}
      <div id="launch-lanes" class="comparison-groups"></div>
      <section class="trace-section" aria-labelledby="launch-trace-title">
        <h3 id="launch-trace-title">编排器的操作记录</h3><div id="launch-trace"></div>
      </section>
    </section>
  </div>
  <aside class="card launch-history no-terms" id="launch-history" aria-labelledby="launch-history-title">
    <h3 id="launch-history-title">任务历史</h3><div id="launch-jobs"></div>
  </aside>
</div>
<dialog id="eval-drawer" class="eval-drawer no-terms" aria-labelledby="eval-drawer-title">
  <div class="eval-drawer-head">
    <div><p id="eval-drawer-context" class="note"></p>
      <div class="eval-head-top"><h3 id="eval-drawer-title"></h3><span id="eval-drawer-status" class="pill"></span></div></div>
    <form method="dialog"><button type="submit" aria-label="关闭">×</button></form>
  </div>
  <div class="eval-drawer-tabs" role="tablist" aria-label="这道题的记录"></div>
  <div id="eval-drawer-body" class="eval-drawer-body" role="tabpanel" tabindex="-1" autofocus></div>
</dialog>
"""

DIALOG = """
<dialog id="detail-panel" class="detail-panel" aria-labelledby="detail-title">
  <div class="detail-heading">
    <div><p id="detail-context"></p><h2 id="detail-title"></h2></div>
    <form method="dialog"><button type="submit" aria-label="关闭详情" autofocus>×</button></form>
  </div>
  <div id="detail-body"></div>
</dialog>
"""
