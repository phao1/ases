"""Markup for the static technical chapters and the generated design document."""

from __future__ import annotations

from html import escape
from pathlib import PurePosixPath
from urllib.parse import quote

from portal_language import group_help, name_markup, window_phrase


TABS = (
    ("launch", "评测任务"), ("reports", "离线报告"), ("architecture", "架构图"),
    ("techniques", "关键技术"), ("design", "设计与进展"),
)
REPORT_TABS = (("comparison", "逐题对比"), ("dashboard", "汇总统计"))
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


def navigation(tabs: tuple[tuple[str, str], ...] = TABS) -> str:
    buttons = "".join(
        f'<button type="button" role="tab" id="tab-{key}" aria-controls="{key}" '
        f'aria-selected="{str(i == 0).lower()}" tabindex="{0 if i == 0 else -1}">{text}</button>'
        for i, (key, text) in enumerate(tabs)
    )
    if tabs == REPORT_TABS:
        return f'<div class="report-tabs" role="tablist" aria-label="查看报告">{buttons}</div>'
    return f'<nav class="portal-tabs" aria-label="门户导航"><div role="tablist">{buttons}</div></nav>'


def panel(key: str, body: str) -> str:
    hidden = "" if key in {"launch", "comparison"} else " hidden"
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
        f'{("<p id=b0-unavailable hidden>仅适用于代码问答</p>" if code == "B0" else "")}</section>'
        for code in ("B", "B0") for group in (glossary["groups"][code],)
    )
    return f'''
<div class="chapter-title">
  <h2>ASES 怎样读代码、改代码</h2>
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
    <label class="check-control"><input id="baseline-toggle" type="checkbox" role="switch" aria-controls="baseline-lane">显示其他解题方法</label>
  </div>
  <div class="flow-toolbar">
    <div class="play-controls">
      <select id="flow-mode" aria-label="任务路径">
        <option value="qa">{escape(glossary["task_types"]["T6"]["name"])}</option>
        <option value="edit">{escape(glossary["task_types"]["T3"]["name"])}</option>
      </select>
      <button type="button" class="primary" id="play-task">播放解题示例</button>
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
    <aside class="baseline-lane" id="baseline-lane" aria-label="其他方法如何解题" hidden>
      <h3>其他方法如何解题</h3>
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
    head = "".join(f'<th scope="col">{"评测方法 · " if tech.get("role") == "foundation" else ""}{escape(tech["title"])}</th>'
                   for tech in content["techniques"])
    matrix = (f'<details class="card question-matrix" open><summary>研究问题与关键技术的对应</summary>'
              f'<div class="matrix-scroll"><table><thead><tr><th scope="col">研究问题</th>{head}</tr></thead>'
              f'<tbody>{"".join(rows)}</tbody></table></div></details>') if questions else ""
    return ('<div class="chapter-title"><h2>关键技术</h2>'
            f'<p>代码太多，一次读不完，怎样分工才能少漏掉线索？这 {len(cards)} 项技术分别处理查找、分工和核对。'
            '点开任意一项，查看实现步骤、实验依据和当前局限。</p></div>'
            f'<div class="tech-grid">{"".join(cards)}</div>'
            + (('<h3 class="support-title">怎样保证比较公平</h3><p class="support-note">'
                '先确定评分规则，再逐次检查模型用量是否超过窗口。</p>'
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


def design_html(chapter: dict) -> str:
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
            badge = '<span class="north-star-badge">核心指标</span>' if star else ""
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
            + f'<section class="design-section"><h3>页面收录的数据</h3><ul class="snapshot-notes">{notes}</ul></section>')


def glossary_html(glossary: dict) -> str:
    methods = ((f"{item['name']}（{code}）", item["explain"]) for code, item in glossary["groups"].items())
    terms = "".join(f'<div><dt>{escape(term)}</dt><dd>{escape(meaning)}</dd></div>'
                    for term, meaning in (*glossary["terms"].items(), *methods))
    return f"""
<dialog id="glossary-section" class="detail-panel glossary-section" aria-labelledby="glossary-title">
  <div class="detail-heading">
    <h2 id="glossary-title">术语和解题方法</h2>
    <form method="dialog"><button type="submit" aria-label="关闭术语表">×</button></form>
  </div>
  <input type="search" id="glossary-search" aria-label="搜索术语" placeholder="搜索实验、整仓一次读入、B0…" autofocus>
  <div class="glossary-list"><dl>{terms}</dl><p id="glossary-empty" role="status" hidden>没有匹配的术语，请换个关键词。</p></div>
</dialog>"""


def techniques_markdown(content: dict) -> list[str]:
    """The key-technique chapter of docs/08, from the same content.json entries as the portal tab."""
    questions = {q["id"]: q["text"] for q in content.get("questions", [])}
    lines = ["", "## 研究问题", "", *(f"{qid}. {text}" for qid, text in questions.items()),
             "", "## 关键技术（harness 层）", "",
             "ASES 让多个助手分头读代码，各自遵守模型的窗口上限。以下 7 项技术说明如何分工、查找和核对。最后一项介绍怎样检查用量和比较成绩。",
             "", "| # | 关键技术 | 状态 | 回答的研究问题 |", "|---|---|---|---|"]
    for i, tech in enumerate(content["techniques"], 1):
        qs = "、".join(str(q) for q in tech.get("questions", []))
        title = ("评测方法 · " if tech.get("role") == "foundation" else "") + tech["title"]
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
                    lines.extend(("**核心指标**", ""))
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
    lines.extend(("", "## 离线报告收录范围", "", *(f"- {note}" for note in chapter["snapshot"]), ""))
    return "\n".join(lines)


CALL_KEY = """
  <div class="call-key" aria-label="调用用量图例">
    <span><i class="key-window"></i>本组窗口上限</span>
    <span><i class="key-small"></i>小窗口上限</span><span>各图用同一刻度，柱高表示这次调用的输入加输出。</span>
  </div>
""".strip("\n")

def reports(generated_at: str, dashboard: str) -> str:
    generated = escape(generated_at.replace("T", " ", 1))
    return f"""
<div class="chapter-title report-title no-terms">
  <h2>离线报告</h2>
  <p>这里保存了生成报告时的实验结果。查看报告不会调用模型。新任务的进度和结果请到「评测任务」查看。</p>
  <div class="report-source"><span>数据生成于 <time datetime="{escape(generated_at)}">{generated}</time></span>
    <button type="button" class="link-button" data-open-tab="launch" data-history>查看最新任务和进度 →</button>
  </div>
</div>
{navigation(REPORT_TABS)}
{panel("comparison", COMPARISON)}
{panel("dashboard", dashboard)}
"""


COMPARISON = f"""
<fieldset id="round-picker" class="round-picker">
  <legend>选择实验或仓库记录</legend><div id="round-cards"></div>
</fieldset>
<p id="round-context" class="round-context"></p>
<label id="launched-picker-label" class="job-picker" hidden>选择报告收录的仓库任务<select id="launched-picker"></select></label>
<section id="window-scale" class="card window-scale" aria-labelledby="window-scale-title" hidden>
  <h3 id="window-scale-title">每次能处理多少内容</h3>
  <p class="note">窗口限制一次请求和回复的总长度。长度用 token 计量，100K 是 10 万，1M 是 100 万。</p>
  <div id="scale-bars"></div><p id="scale-caption" class="note"></p>
</section>
<section id="round-overview" class="compare-section" aria-labelledby="overview-title" hidden>
  <div class="overview-head"><h3 id="overview-title">各组成绩与用量</h3>
    <label class="check-control" id="legacy-field" hidden><input type="checkbox" id="legacy-toggle">显示旧版 ASES</label>
  </div>
  <p id="overview-summary" class="case-takeaway" hidden></p>
  <div id="overview-verdicts" class="overview-verdicts" hidden></div>
  <div id="overview-groups" class="comparison-groups"></div>
  <details id="overview-extra" class="case-disclosure" hidden>
    <summary>查看其他小窗口方案</summary><div class="comparison-groups"></div>
  </details>
  <div id="overview-legacy" class="comparison-groups" hidden></div>
  <p id="overview-meter-note" class="note" hidden>短线标出小窗口上限。各组只统计参与的题目，横向比较时请看两组共同作答的题。</p>
</section>
<section class="compare-section" aria-labelledby="case-title">
  <h3 id="case-title">逐题对比</h3>
  <div class="compare-controls" id="case-controls">
    <label>选择题目<select id="case-picker"></select></label>
    <label id="repeat-field" hidden>第几次做这道题<select id="repeat-picker"></select></label>
  </div>
  <div id="case-browser" hidden>
    <details id="case-prompt" class="card case-disclosure"><summary>查看题目原文</summary><pre></pre></details>
    <div id="case-truth" class="card case-truth"></div>
    <p id="case-takeaway" class="case-takeaway"></p>
    <div id="case-report-details" hidden></div>
    <div id="primary-groups" class="comparison-groups"></div>
    <details id="extra-groups" class="case-disclosure"><summary>查看其他小窗口方案</summary>
      <div class="comparison-groups"></div></details>
    <div id="legacy-groups" class="comparison-groups" hidden></div>
    <section class="compare-section" id="call-replay" aria-labelledby="replay-title">
      <h3 id="replay-title">逐次查看模型用量</h3>
      <p class="note">按下一步，查看各组第几次请求模型、用了多少 token。也可以按时间播放。</p>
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
      <details id="replay-extra" class="case-disclosure" hidden><summary>回放其他小窗口方案</summary>
        <div class="comparison-groups"></div></details>
      <div id="replay-legacy" class="comparison-groups" hidden></div>
    </section>
    <section class="trace-section" aria-labelledby="trace-title">
      <h3 id="trace-title">ASES 的解题步骤</h3>
      <p class="note">这里记录 ASES 如何查找、核对和修改代码。一步操作可能请多位助手阅读文件，因此可能调用模型多次。</p>
      <div id="case-trace" class="comparison-groups"></div>
    </section>
  </div>
  <p class="empty" id="comparison-empty" role="status">这份报告没有收录逐题记录。</p>
  <p class="note" id="comparison-export" hidden>这份报告只收录了部分调用、步骤、题目或原文。</p>
</section>
"""


def batch_launch(glossary: dict) -> str:
    groups = []
    for code in ("C", "B", "B0", "A", "C1", "R"):
        item = glossary["groups"][code]
        disabled = "checked disabled" if code == "C" else ""
        groups.append(
            f'<div class="launch-group"><label><input type="checkbox" name="groups" value="{code}" '
            f'aria-describedby="batch-method-{code} batch-hint-{code}" {disabled}><span>{escape(item["name"])}</span></label>'
            f'<p id="batch-method-{code}">{escape(item["portal_line"])}</p><small id="batch-hint-{code}"></small></div>'
        )
    return f"""
<form id="batch-form" class="card launch-form">
  <div><h3>用本机题目做评测</h3>
    <p class="note">评测集是一套带评分规则的题目。第一次可以先试 3 题，确认能运行后再增加题量。题目在本机运行，代码会发给所选的模型服务。</p></div>
  <fieldset class="launch-groups"><legend>选择评测集</legend><div id="batch-suites" class="launch-group-grid"></div></fieldset>
  <fieldset class="launch-groups"><legend>题目数量</legend><div class="launch-choice-row">
    <label><input type="radio" name="amount" value="3" checked> 先试 3 题</label>
    <label><input type="radio" name="amount" value="10"> 10 题</label>
    <label><input type="radio" name="amount" value="all"> 全部</label>
  </div></fieldset>
  <div class="launch-fields">
    <label>模型配置文件<select name="model_config" required></select></label>
    <label>模型<select name="model_profile" required></select></label>
    <div class="launch-wide launch-actions"><button type="button" id="batch-model-test">测试模型</button>
    <button type="button" data-configure-model hidden>配置连接</button></div>
    <div id="batch-model-result" class="launch-wide" role="status" hidden></div>
    <label class="launch-wide">执行程序（内核）<select name="kernel" required></select></label>
    <p class="launch-wide note">模型负责回答问题，执行程序负责查文件和改代码。测试模型会发送少量请求，可能产生费用。</p>
    <ul class="launch-wide launch-hints" id="batch-kernel-hints" hidden></ul>
  </div>
  <fieldset class="launch-groups"><legend>要比较的解题方法</legend><p class="note">ASES 默认参加。多选一种方法，就会多做一遍适用的题目。</p><div class="launch-group-grid">{"".join(groups)}</div></fieldset>
  <div class="launch-fields">
    <label class="launch-wide">每次调用的窗口上限<select name="window_preset" aria-describedby="batch-window-hint">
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
      <label>最多同时运行几道题<input name="concurrency" type="number" min="1" value="2" required></label>
      <label>每组重复作答几轮<input name="reps" type="number" min="1" value="1" required></label>
      <p class="launch-wide note" id="batch-machine"></p>
      <fieldset class="launch-groups launch-wide"><legend>选择 ASES 使用哪些能力</legend><div id="batch-techniques" class="launch-fields"></div></fieldset>
      <label>隔离<select name="isolation">
        <option value="auto">自动选择</option><option value="bwrap">使用系统隔离</option><option value="none">无隔离</option>
      </select></label>
    </div>
  </details>
  <div class="launch-fields" data-batch-price hidden>
    <label>任务预算上限（美元）<input name="budget_usd" type="number" min="0" step="any" value="1" disabled required></label>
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
    <h4 id="batch-active-title">正在作答的题目</h4><div id="batch-active"></div>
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
      <div class="eval-form-head"><h3>自选公司平台上的题目</h3><p id="eval-platform-status" role="status"></p></div>
      <form id="eval-platform-form" class="launch-form" hidden>
        <fieldset class="segmented no-terms" id="eval-goal">
          <legend>这次要做什么</legend>
          <label><input type="radio" name="goal" value="run" checked> 评测一个程序</label>
          <label><input type="radio" name="goal" value="compare"> 对比多种方案</label>
        </fieldset>
        <p class="note" id="eval-goal-help"></p>
        <div class="launch-fields eval-main-fields">
          <label><span>评测集</span><select name="eval_set" required></select></label>
          <label><span>题目</span><select name="task_choice"></select></label>
          <label><span>大模型</span><select name="model_choice"></select></label>
          <label><span>每题重复几轮</span><input type="number" name="repeats" value="1" min="1" max="10" step="1" required></label>
          <label class="launch-wide" id="eval-manual-tasks" hidden><span>题目编号</span>
            <input name="tasks" autocomplete="off" placeholder="多个编号用逗号分隔" disabled>
          </label>
          <label class="launch-wide" id="eval-manual-model" hidden><span>大模型名称</span>
            <input name="model" autocomplete="off" disabled>
          </label>
        </div>
        <div id="eval-arms" class="eval-arms" hidden>
          <div class="eval-arms-head">
            <div><h4>比较哪几种方案</h4><p class="note">勾选要启用的能力。第一行是对照组，其他行都与它做相同的题。</p></div>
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
          <summary>程序版本、分组和判题设置</summary>
          <fieldset class="launch-groups" id="eval-program-choice"><legend>选择答题程序</legend><div class="launch-choice-row">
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
            <label><span>平台分组标签</span><select name="variant"><option value="new">新方案（new）</option>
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
            <label class="launch-wide"><span>平台地址（可直接粘贴平台首页网址）</span>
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
        hint = '<small id="launch-b0-hint">仅适用于代码问答</small>' if code == "B0" else ""
        groups.append(
            f'<div class="launch-group"><div><label><input type="checkbox" name="groups" value="{code}" '
            f'{attrs.get(code, "")}>{name_markup(glossary, "groups", code, help_button=False)}</label>'
            f'{group_help(glossary, code)}</div>'
            f'<span data-launch-window="{window}">{window_phrase(round_example[window])}</span>'
            f'<p>{escape(item["portal_line"])}</p>{hint}</div>'
        )
    return f"""
<div class="chapter-title launch-title no-terms">
  <h2>评测任务</h2>
  <p>让 ASES 或其他编程助手做题，比较答对了多少、用了多久、花了多少钱。</p>
  <button class="link-button history-jump" type="button" data-history>查看任务历史 ↓</button>
</div>
<div class="card launch-placeholder" id="launch-placeholder">
  <h3>当前打开的是离线文件</h3>
  <p>新建任务、查看实时进度和最新结果，需要在运行 ASES 的电脑上打开本地门户。</p>
  <div class="launch-preview" role="group" aria-label="任务进度示例">
    <p class="launch-preview-caption">任务进度示例</p>
    <div class="launch-choice-row"><strong>{escape(glossary["suites"]["s0"]["name"])}</strong><span>先试 3 题</span></div>
    <label>{escape(glossary["groups"]["C"]["name"])} · 已完成 2 / 3 <progress value="2" max="3"></progress></label>
    <label>{escape(glossary["groups"]["B"]["name"])} · 已完成 1 / 3 <progress value="1" max="3"></progress></label>
  </div>
  <p>在 Windows 上双击 <code>start-portal.bat</code>，或在 ASES 仓库根目录运行 <code>.venv/bin/python -m ases portal serve</code>。</p>
  <p><a href="http://127.0.0.1:8765/#launch">打开本地门户</a></p>
  <button type="button" data-open-tab="comparison">先看离线报告</button>
</div>
<div id="launch-app" class="launch-layout" hidden>
  <div class="launch-main">
    <p id="launch-connection" class="note" role="status">正在连接本地服务</p>
    <button type="button" id="launch-back" class="link-button" hidden>← 新建任务</button>
    <div id="launch-new">
    <fieldset class="task-modes no-terms">
      <legend>新建任务</legend>
      <label><input type="radio" name="suite-source" value="experiment" checked aria-controls="experiment-builder">
        <strong>平台预设实验</strong><span>在公司平台同题比较两组</span></label>
      <label><input type="radio" name="suite-source" value="eval-platform" aria-controls="launch-platform-eval">
        <strong>平台自选评测</strong><span>在公司平台选题和程序</span></label>
      <label><input type="radio" name="suite-source" value="local" aria-controls="batch-form">
        <strong>本机评测集</strong><span>用内置题目比较解题方法</span></label>
      <label><input type="radio" name="suite-source" value="compare" aria-controls="launch-form">
        <strong>自己的仓库</strong><span>提一个问题或要求改代码</span></label>
    </fieldset>
    <section id="experiment-builder" class="card no-terms" aria-label="平台预设实验" hidden>
      <p class="experiment-intro"><strong>实验是什么？</strong> 让编程助手做一批题，看看用哪种方法答对得更多。每种方法算一组，各组都做一遍算一轮。一次实验在「任务历史」里记为一条任务。</p>
      <header>
        <div><h3 id="experiment-title">用 1 道题比较两组</h3><p id="experiment-total"></p></div>
        <button type="button" id="experiment-start" class="primary" disabled>启动任务</button>
      </header>
      <p id="experiment-purpose">用同一模型比较 ASES 200K 和原生 OpenCode 1M 的判题结果、Token 消耗和耗时。</p>
      <p class="note" id="experiment-dispatch" hidden>点击「启动任务」会为每组打包并上传新版本。即使代码没变，文件的 SHA-256 也会更新。补传或按原版本提交时沿用原文件。</p>
      <p id="experiment-status" role="status"></p>
      <div id="experiment-preview" hidden></div>
      <details id="experiment-adjust" hidden><summary>更换实验方案、评测集或模型</summary>
      <fieldset id="experiment-controls" disabled>
        <div class="experiment-choices">
          <label>实验方案<select id="experiment-recipe"></select></label>
          <label hidden>要验证的能力<select id="experiment-focus"></select></label>
          <label>平台评测集<select id="experiment-suite"></select></label>
          <label>答题模型<select id="experiment-model"></select></label>
          <label hidden>网关模型 ID<input type="text" id="experiment-custom" placeholder="myai/…" autocomplete="off"></label>
        </div>
        <label class="experiment-check"><input type="checkbox" id="experiment-batch">
          逐题提交，自动补取执行记录，重启后继续</label>
        <label id="experiment-retries" hidden>缺包时最多重试
          <input id="experiment-max-retries" type="number" min="0" step="1" value="2"> 次</label>
        <label class="experiment-check" hidden><input type="checkbox" id="experiment-capacity">
          <span id="experiment-capacity-label"></span></label>
        <div id="experiment-analysis">
          <label class="experiment-check"><input type="checkbox" id="experiment-inferhub" checked>
            用本机 InferHub 分析做题记录</label>
          <p class="note">交给 DSH 分析时请取消勾选。完成后在「执行诊断与优化建议」下载本地分析包。</p>
          <details id="experiment-model-settings"><summary>分析模型</summary>
            <label>模型 ID<input id="experiment-analyst" type="text" maxlength="256" placeholder="留空使用本机模型列表第一项"></label>
            <p>门户将记录摘要发送到本机 127.0.0.1:8787。如果连接失败，仍会按本机规则生成分析。</p>
          </details>
        </div>
      </fieldset>
      </details>
      <details class="experiment-targets"><summary>如何判断实验结果</summary><p>单题试跑只检查流程。比较多组成绩时，先看同一批题的通过率差，再看费用和耗时。</p><dl id="experiment-targets"></dl></details>
      <footer>
        <button id="experiment-reload" type="button" class="link-button">刷新题目和模型</button>
        <button id="experiment-settings" type="button" class="link-button">设置平台连接</button>
      </footer>
    </section>
    <div class="card launch-first-run" id="launch-first-run" hidden>
      <h3>先连接一个模型</h3>
      <p>在「配置模型连接」中填写接口地址和模型信息。保存后，点「测试模型」检查能否收到回复。</p>
    </div>
    <details class="card launch-form launch-advanced" id="launch-model-editor" hidden>
      <summary>配置模型连接</summary>
      <div class="launch-fields">
        <label>配置名称<input name="connection_name" placeholder="例如 inferhub" autocomplete="off"></label>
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
          <label><input type="checkbox" name="connection_stream">使用流式回复（SSE）</label>
          <label><input type="checkbox" name="connection_shared">同时更新使用原地址的本机配置</label>
        </div>
        <div class="launch-wide launch-actions">
          <button type="button" id="launch-read-model">载入所选配置</button>
          <button type="button" id="launch-find-models">读取模型列表</button>
          <button type="button" id="launch-import-models" hidden>导入全部模型</button>
          <button type="button" id="launch-save-model">保存到本地配置</button>
        </div>
        <p id="launch-model-editor-status" class="launch-wide note" role="status" hidden></p>
      </div>
    </details>
{batch_launch(glossary).strip()}
    <form id="launch-form" class="card launch-form" hidden>
      <div><h3>在自己的代码仓库上测试</h3><p class="note">每组使用一份相同的代码副本。运行时会把任务描述和相关代码发给所选模型，请确认可以分享这些内容。</p></div>
      <div class="launch-fields">
        <label>代码仓库<input name="repo" required placeholder="门户所在电脑上的目录或 Git 地址" autocomplete="off"></label>
        <label>代码版本（可选）<input name="ref" placeholder="分支、标签或提交" autocomplete="off"></label>
        <label>任务类型<select name="mode" aria-describedby="launch-mode-hint">
          <option value="edit">{escape(glossary["task_types"]["U1"]["name"])}</option>
          <option value="qa">{escape(glossary["task_types"]["U2"]["name"])}</option>
        </select></label>
        <label id="launch-answer-format" hidden>答复格式（可选）<input name="answer_format" placeholder="例如，按文件分点列出"></label>
        <p id="launch-mode-hint" class="launch-wide note"></p>
        <label class="launch-wide">需求或问题描述<textarea name="prompt" rows="5" required></textarea></label>
      </div>
      <fieldset class="launch-groups">
        <legend>模型和执行程序</legend>
        <div class="launch-fields">
          <label>执行程序（内核）<select name="kernel" required></select></label>
          <label>模型配置文件<select name="model_config" required aria-describedby="launch-model-config-hint"></select></label>
          <label>模型<select name="model_profile" required></select></label>
          <div class="launch-model-action launch-actions"><button type="button" id="launch-model-test" disabled>测试模型</button>
          <button type="button" data-configure-model hidden>配置连接</button></div>
          <p class="launch-wide note" id="launch-model-config-hint" hidden></p>
          <p class="launch-wide note">执行程序负责查文件和改代码。测试模型会发送少量请求，可能产生费用。估算费用不会调用模型。</p>
          <ul class="launch-wide launch-hints" id="launch-kernel-hints" hidden></ul>
          <div class="launch-wide" id="launch-model-result" role="status" hidden></div>
        </div>
      </fieldset>
      <fieldset class="launch-groups"><legend>要比较的解题方法</legend>
        <div class="launch-group-grid">{"".join(groups)}</div>
      </fieldset>
      <p class="note">窗口是一次请求和回复合计能用的 token 数。ASES 用小窗口，另一个助手可以用大窗口。两者都不能超过所选模型的上限。</p>
      <div class="launch-fields launch-numbers">
        <label>小窗口（token）<input name="small_window" required type="number" min="1" value="{round_example['small']}"></label>
        <label>大窗口（token）<input name="big_window" required type="number" min="1" value="{round_example['big']}"></label>
        <label id="launch-price">任务预算上限（美元）<input name="budget_usd" required type="number" min="0" step="any" value="1"></label>
        <label class="launch-wide">测试命令（可选）<input name="test_command" aria-describedby="test-hint" placeholder="例如 python -m pytest -q" autocomplete="off"></label>
      </div>
      <p id="test-hint" class="note">填写后，系统会在原始副本和各组的副本上执行这条命令，按退出码判断是否通过。留空只展示答复和改动，需自行判断。</p>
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
            <a id="eval-job-logs" class="button-link" download aria-describedby="eval-job-logs-note" hidden>下载原始日志 ZIP</a>
          </div>
        </div>
        <p id="eval-job-meta" class="eval-meta"></p>
        <p id="eval-job-logs-note" class="eval-meta" hidden></p>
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
        <h3 id="launch-trace-title">ASES 的解题步骤</h3><div id="launch-trace"></div>
      </section>
    </section>
  </div>
  <aside class="card launch-history no-terms" id="launch-history" aria-labelledby="launch-history-title">
    <h3 id="launch-history-title" tabindex="-1">任务历史</h3>
    <p class="history-tip">选择任务，查看进度、逐题结果和报告。</p>
    <div id="launch-jobs"></div>
    <div class="history-footer"><button type="button" class="link-button" data-open-tab="comparison">浏览离线报告 →</button>
      <p>回看页面生成时保存的结果，不会启动任务。</p></div>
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
