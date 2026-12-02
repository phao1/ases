"""Markup for the static technical chapters and the generated design document."""

from __future__ import annotations

from html import escape
from pathlib import PurePosixPath
from urllib.parse import quote


TABS = (
    ("architecture", "架构图"), ("techniques", "关键技术"), ("comparison", "任务对比"),
    ("design", "设计与进展"), ("dashboard", "实验数据"), ("launch", "发起对比任务"),
)
STATUS = {"done": "已实现", "partial": "部分实现", "todo": "尚未实现"}
VERIFICATION = {"verified": "已验证", "implemented": "已实现未验证"}
DESIGN_SECTIONS = (
    ("overview", "总体设计"), ("milestones", "已完成里程碑"), ("findings", "结论与局限"), ("next", "下一步计划"),
)
PLAN_FIELDS = (("goal", "目标"), ("method", "做法"), ("acceptance", "验收标准"), ("dependency", "依赖"))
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


def architecture(content: dict) -> str:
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
    <label class="check-control"><input id="baseline-toggle" type="checkbox" role="switch" aria-controls="baseline-lane">对照组路径</label>
  </div>
  <div class="flow-toolbar">
    <div class="play-controls">
      <select id="flow-mode" aria-label="任务路径">
        <option value="qa">问答 · 全仓审计</option>
        <option value="edit">修改 · 跨模块变更</option>
      </select>
      <button type="button" class="primary" id="play-task">播放一个任务</button>
    </div>
    <p id="flow-caption" role="status" aria-live="polite">路径播放展示 C 组的示例步骤。</p>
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
    <aside class="baseline-lane" id="baseline-lane" aria-label="对照组路径" hidden>
      <h3>对照组路径</h3>
      <p>以 R2 的窗口为例</p>
      <section><h4>B · Pi @ 1M</h4><ol><li>同题独立工作区</li><li>一个 Pi Agent 用工具探索</li>
      <li>每次调用由网关计量</li><li>提交答案或修改并评分</li></ol></section>
      <section id="b0-flow"><h4>B0 · 整仓单次 @ 1M</h4><ol><li>同一问答题</li><li>读取整仓源码</li>
      <li>一次大窗模型请求，经同一网关</li><li>按同一真值评分</li></ol></section>
      <p id="b0-unavailable" hidden>B0 仅用于问答。</p>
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
        shapes = []
        for i, label in enumerate(labels):
            x = 6 + 114 * i
            shapes.append(f'<path class="tech-node" d="M{x} 15h96v36h-96z"/>'
                          f'<text x="{x + 48}" y="33" font-size="12" text-anchor="middle">{escape(label)}</text>')
            if i < len(labels) - 1:
                shapes.append(f'<path class="tech-arrow" d="M{x + 99} 33h12m-4-4 4 4-4 4"/>')
        visual = "".join(shapes)
    else:
        rows = []
        for index, (label, value, total) in enumerate(zip(labels, info["values"], info["totals"], strict=True)):
            y = 22 + index * 24
            end = 64 + (value / total) * 211
            rows.append(f'<text x="52" y="{y}" font-size="12" text-anchor="end">{escape(label)}</text>'
                        f'<path class="tech-track" d="M64 {y}H275"/>'
                        f'<path class="tech-bar" d="M64 {y}H{end:.2f}"/>'
                        f'<text x="289" y="{y}" font-size="12" text-anchor="start">{value}/{total}</text>')
        visual = "".join(rows)
    caption = escape(info["caption"])
    return (f'<svg class="tech-svg" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 336 67" '
            f'role="img" aria-label="{caption}">{visual}</svg>')


def techniques(content: dict) -> str:
    cards = []
    for tech in content["techniques"]:
        verified = VERIFICATION[tech["verification"]]
        cards.append(
            f'<button type="button" class="tech-card card" data-technique="{tech["id"]}" aria-haspopup="dialog">'
            f'<span class="verification {tech["verification"]}">{verified}</span>'
            f'<strong>{escape(tech["title"])}</strong><span class="tech-sub">{escape(tech["subtitle"])}</span>'
            f'{technique_diagram(tech)}<small>{escape(tech["diagram"]["caption"])}</small></button>'
        )
    return ('<div class="chapter-title"><h2>关键技术</h2>'
            '<p>查看每种技术承担的工作、实测证据和适用边界。</p></div>'
            f'<div class="tech-grid">{"".join(cards)}</div>')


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
            if key == "next":
                detail = '<dl>' + "".join(f"<dt>{label}</dt><dd>{escape(item[field])}</dd>"
                                          for field, label in PLAN_FIELDS) + '</dl>'
            else:
                detail = f'<p>{escape(item["text"])}</p>'
            if commands := item.get("commands"):
                detail += '<pre><code>' + escape("\n".join(commands)) + '</code></pre>'
            items.append(f'<article class="card design-card"><h4>{escape(item["title"])}</h4>'
                         f'{detail}{evidence_links(item)}</article>')
        sections.append(f'<section class="design-section"><h3>{title}</h3><div class="design-{key}">'
                        f'{"".join(items)}</div></section>')
    notes = "".join(f"<li>{escape(note)}</li>" for note in chapter["snapshot"])
    return (f'<div class="chapter-title"><h2>{escape(chapter["title"])}</h2>'
            f'<p>{repository_link("docs/08-ASES总体设计与路线.md", "阅读 Markdown 设计文档")}</p></div>'
            + "".join(sections)
            + f'<section class="design-section"><h3>门户快照</h3><ul class="snapshot-notes">{notes}</ul></section>')


def design_markdown(chapter: dict) -> str:
    lines = [f'# {chapter["title"]}', "", "<!-- 由 scripts/build_portal.py 从 docs/portal/content.json 生成。 -->"]
    for key, title in DESIGN_SECTIONS:
        lines.extend(("", f"## {title}"))
        for item in chapter[key]:
            lines.extend(("", f'### {item["title"]}', ""))
            if key == "next":
                lines.extend(f'- **{label}**　{item[field]}' for field, label in PLAN_FIELDS)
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
    lines.extend(("", "## 门户快照", "", *(f"- {note}" for note in chapter["snapshot"]), ""))
    return "\n".join(lines)


CALL_KEY = """
  <div class="call-key" aria-label="调用图图例">
    <span><i class="key-delivered"></i>成功交付</span><span><i class="key-rejected"></i>超窗拒绝</span>
    <span><i class="key-other"></i>错误 / 未计量</span><span><i class="key-window"></i>本组窗口</span>
    <span><i class="key-small"></i>小窗基准</span><span>纵轴共享，横轴为本组调用顺序</span>
  </div>
""".strip("\n")

COMPARISON = f"""
<div class="chapter-title">
  <h2>同一道题，各组怎么做</h2>
  <p>从实验或发起的任务中选择一题，比较各组的结果、逐调用用量和 C 的编排动作。</p>
</div>
<div class="compare-controls">
  <label>对比来源<select id="ratio-picker"></select></label>
  <label>任务<select id="case-picker"></select></label>
  <label id="repeat-field" hidden>重复<select id="repeat-picker"></select></label>
</div>
<div id="case-browser" hidden>
  <details id="case-prompt" class="card case-disclosure"><summary>题目</summary><pre></pre></details>
  <div id="case-truth" class="card case-truth"></div>
  <p id="case-takeaway" class="case-takeaway" aria-live="polite"></p>
  <div id="case-report-details" hidden></div>
  {CALL_KEY}
  <div id="primary-groups" class="comparison-groups"></div>
  <details id="extra-groups" class="case-disclosure"><summary>同窗参照 A / 消融 C1</summary><div></div></details>
  <section class="trace-section" aria-labelledby="trace-title">
    <h3 id="trace-title">C 的步骤轨迹</h3><div id="case-trace"></div>
  </section>
</div>
<p class="empty" id="comparison-empty" role="status">数据未在本机生成</p>
<p class="note" id="comparison-export" hidden>快照已缩减，部分调用、轨迹、文本、差异或任务已省略。</p>
"""

LAUNCH = f"""
<div class="chapter-title"><h2>发起对比任务</h2></div>
<div class="card launch-placeholder" id="launch-placeholder">
  <h3>需要本地运行服务</h3>
  <p>运行 <code>.venv/bin/python -m ases portal serve</code>，然后在本地门户配置仓库、运行对照组并查看实时事件。</p>
  <p><a href="http://127.0.0.1:8765/#launch">打开本地门户</a></p>
  <button type="button" data-open-tab="comparison">查看已完成的任务对比</button>
</div>
<div id="launch-app" class="launch-layout" hidden>
  <div class="launch-main">
    <form id="launch-form" class="card launch-form">
      <div class="launch-fields">
        <label>代码仓<input name="repo" required placeholder="本地路径或 Git URL" autocomplete="off"></label>
        <label>Git ref（可选）<input name="ref" placeholder="分支、标签或提交" autocomplete="off"></label>
        <label>任务类型<select name="mode"><option value="edit">需求开发</option><option value="qa">代码问答</option></select></label>
        <label id="launch-answer-format" hidden>答复格式（可选）<input name="answer_format"></label>
        <label class="launch-wide">需求或问题描述<textarea name="prompt" rows="5" required></textarea></label>
      </div>
      <fieldset class="launch-groups"><legend>组别</legend>
        <label><input type="checkbox" name="groups" value="C" checked disabled>实验组 C</label>
        <label><input type="checkbox" name="groups" value="B" checked>对照组 B</label>
        <label><input type="checkbox" name="groups" value="B0" disabled>B0（仅问答）</label>
        <label><input type="checkbox" name="groups" value="A">A</label>
        <label><input type="checkbox" name="groups" value="C1">C1</label>
      </fieldset>
      <div class="launch-fields launch-numbers">
        <label>小窗（token）<input name="small_window" required type="number" min="1" value="200000"></label>
        <label>大窗（token）<input name="big_window" required type="number" min="1" value="1000000"></label>
        <label>预算上限（USD）<input name="budget_usd" required type="number" min="0" step="any" value="1"></label>
        <label class="launch-wide">测试命令（可选）<input name="test_command" placeholder="例如 python -m pytest -q" autocomplete="off"></label>
      </div>
      <label class="check-control"><input type="checkbox" id="launch-confirm"><span id="launch-confirm-label"></span></label>
      <div class="launch-actions">
        <button type="button" id="launch-estimate-button">估算</button>
        <button type="submit" class="primary" id="launch-start-button" disabled>开始</button>
      </div>
      <div id="launch-estimate" role="status"></div>
      <p id="launch-error" class="launch-error" role="alert" hidden></p>
    </form>
    <section id="launch-job" aria-labelledby="launch-job-title" hidden>
      <div class="launch-job-head">
        <div><h3 id="launch-job-title"></h3><p id="launch-job-status" role="status"></p></div>
        <button type="button" id="launch-cancel" hidden>取消任务</button>
        <a id="launch-report-link" hidden>report.md</a>
      </div>
      <label class="card run-meter launch-budget"><span id="launch-cost"></span><meter id="launch-cost-meter" min="0"></meter></label>
      <div id="launch-outcome" hidden></div>
      {CALL_KEY}
      <div id="launch-lanes" class="comparison-groups"></div>
      <section class="trace-section" aria-labelledby="launch-trace-title">
        <h3 id="launch-trace-title">C 的步骤轨迹</h3><div id="launch-trace"></div>
      </section>
    </section>
  </div>
  <aside class="card launch-history" aria-labelledby="launch-history-title">
    <h3 id="launch-history-title">任务历史</h3><div id="launch-jobs"></div>
  </aside>
</div>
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
