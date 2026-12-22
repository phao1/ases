"""Portable, script-free HTML view of a completed local review. No platform I/O."""

from html import escape

from ases.eval_advice import fmt
from ases.eval_iteration import finish_fact, progress_facts
from ases.eval_performance import grade
from ases.eval_profile_inputs import proposal_facts

_STYLE = """
*{box-sizing:border-box}body{margin:0;background:#f5f7fa;color:#152a42;font:15px/1.65 system-ui,"Microsoft YaHei",sans-serif;
font-variant-numeric:tabular-nums;overflow-wrap:anywhere}main{max-width:1140px;margin:auto;padding:36px 24px 80px}
header{padding:26px 30px;background:#122c44;color:white;border-radius:14px}header small{color:#96e4d6;letter-spacing:.11em}
header p{color:#d9e7f1;margin:5px 0}h1,h2,h3,p{margin:0 0 .5rem}h1{font-size:clamp(23px,4vw,34px);line-height:1.35}
h2{font-size:21px;margin-top:28px}h3{font-size:17px}small,.note{color:#526980;font-size:13px}
nav{display:flex;gap:18px;flex-wrap:wrap;margin:20px 0}a{color:#005b88;text-underline-offset:4px}
article,.box,.tile{border:1px solid #dce4ec;background:white;border-radius:12px;padding:18px 20px;margin:10px 0}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,218px),1fr));gap:12px}
.tile{display:flex;flex-direction:column;margin:0;padding:14px 16px}.tile strong{font-size:23px;color:#006963}
.scroll{overflow:auto}table{width:100%;border-collapse:collapse;font-size:14px;white-space:nowrap}
th,td{text-align:right;padding:8px 12px;border-bottom:1px solid #e7edf2}th:first-child,td:first-child{text-align:left}
th{background:#eef3f6}td:nth-child(2){color:#006963}b{color:#173f5d}
.bar{display:flex;height:17px;background:#eef3f7;border-radius:5px;overflow:hidden;margin:5px 0 12px}
.bar i{display:block}figure{margin:0}i.a{background:#307d80}i.b{background:#7ab9af}i.c{background:#7087c0}i.d{background:#e9994b}
.duo{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,285px),1fr));gap:14px 30px;margin-top:10px}
.duo .bar{height:9px;margin:0}.pair{display:grid;grid-template-columns:auto minmax(100px,auto);align-items:center}
.pair span{text-align:right;font-size:13px}.key{display:inline-block;width:.8em;height:.8em;border-radius:2px}
.tag{font-size:13px;color:#8b3808;background:#fff0df;border-radius:5px;padding:4px 7px;margin-right:8px}
code{font-size:13px;color:#335372;white-space:normal}.warn{border-left:4px solid #dd883d;padding-left:12px}
@media(max-width:620px){main{padding:14px}header,article,.box{padding:14px}.grid{gap:8px}nav{gap:12px}}
@media print{body{background:white;font-size:12px}main{padding:0}nav{display:none}article,.tile,tr{break-inside:avoid}
table{white-space:normal;font-size:11px}th,td{padding:4px}*{print-color-adjust:exact}}
"""

_METRICS = [
    ("平台耗时", "platform_s", " 秒"), ("程序耗时", "program_s", " 秒"), ("模型 API 累计", "api_s", " 秒"),
    ("平台 Token", "platform_tokens", ""), ("日志总量（含缓存）", "total", ""), ("不含缓存总量", "uncached", ""),
    ("输入（含缓存）", "incoming", ""), ("缓存读取", "read", ""), ("缓存写入", "write", ""),
    ("非缓存输入", "fresh", ""), ("输出", "output", ""), ("输入缓存命中率", "hit", "%"),
    ("模型请求", "requests", ""), ("平均每次 Token", "mean", ""), ("工具调用", "tools", ""),
    ("工具报错", "errors", ""), ("运行窗口", "window", ""), ("单次已交付峰值", "max_delivered_tokens", ""),
    ("峰值 / 窗口", "peak_share", "%"), ("窗口拒绝", "rejected", ""), ("未计量", "unmetered", ""),
    ("费用（美元）", "usd", "")]


def _e(value) -> str:
    return escape(str(value if value is not None else "—"))


def _cases(r: dict, group: str) -> str:
    pair = r["scores"].get(group)
    return f"{pair[0]:,}/{pair[1]:,}" if pair else "待核对" if r["grades_conflict"] else "—"


def _headline(rows: list, ratios: dict) -> str:
    if len(rows) > 2:
        return '<p class="note">本轮有多个方案，按组列出观测值。配对分析见原实验报告。</p>'
    names = " / ".join(_e(r["name"]) for r in rows)
    cards = [("平台判题", " / ".join(grade(r["passed"]) for r in rows), " / ".join(r["health"] for r in rows))]
    for label, var, unit in (("平台耗时", "platform_s", " 秒"), ("总 Token（含缓存）", "total", ""),
                             ("不含缓存 Token", "uncached", "")):
        values = " / ".join(fmt(r[var], unit) for r in rows)
        cards.append((label, fmt(ratios.get(var), "×") if len(rows) > 1 else values,
                      values if len(rows) > 1 else rows[0]["name"]))
    return f'<p><b>{names}</b></p><div class="grid">' + "".join(
        f'<div class="tile"><small>{_e(k)}</small><strong>{_e(v)}</strong><small>{_e(h)}</small></div>'
        for k, v, h in cards) + "</div>"


def _bars(rows: list, ratios: dict) -> str:
    if not ratios:
        return ""
    legend = "　　 ".join(f'<i class="key {c}"></i> {_e(r["name"])}' for c, r in zip("ac", rows))
    figures = []
    for key, name, unit in (("platform_s", "平台耗时", " 秒"), ("program_s", "程序耗时", " 秒"),
                            ("total", "含缓存 Token", ""), ("uncached", "不含缓存 Token", ""),
                            ("requests", "模型请求", " 次"), ("output", "输出 Token", "")):
        if ratios.get(key) is None:
            continue
        largest = max(r[key] for r in rows)
        lines = "".join(
            f'<div class="pair"><div class="bar"><i class="{c}" style="width:{r[key]/largest:.4%}"></i>'
            f'</div><span>{fmt(r[key], unit)}</span></div>' for c, r in zip("ac", rows))
        figures.append(f"<figure><b>{name}　{fmt(ratios[key], '×')}</b>{lines}</figure>")
    if not figures:
        return ""
    return (f'<div class="box">{legend}　<small>每项以两组较大值为满格。</small>'
            f'<div class="duo">{"".join(figures)}</div></div>')


def _table(rows: list, ratios: dict) -> str:
    def line(label, values, extra="—"):
        cells = "".join(f"<td>{_e(val)}</td>" for val in values)
        return f"<tr><td>{label}</td>{cells}" + (f"<td>{extra}</td>" if ratios else "") + "</tr>"

    heads = "".join(f"<th>{_e(r['name'])}</th>" for r in rows)
    content = line("平台判题", [grade(r["passed"]) for r in rows])
    content += line("程序状态", [f"{r['health']} · exit {fmt(r['exit'])}" for r in rows])
    for group, label in (("f2p", "新行为验收 f2p"), ("p2p", "回归 p2p")):
        content += line(label, [_cases(r, group) for r in rows])
    for label, key, suffix in _METRICS:
        content += line(label, [fmt(r[key], suffix) for r in rows], fmt(ratios.get(key), "×"))
    content += line("执行窗口核验", ["已核实" if r["verified"] else "未核实" for r in rows])
    return ('<div class="box scroll"><table><thead><tr><th>指标</th>' + heads +
            ("<th>ASES / OpenCode</th>" if ratios else "") + "</tr></thead><tbody>" + content +
            "</tbody></table></div>")


def _composition(rows: list) -> str:
    top = max((r["total"] or 0 for r in rows), default=0)
    text = ""
    for r in rows:
        parts = [r[x] for x in ("read", "write", "fresh", "output")]
        if not r["total"] or any(x is None for x in (parts[0], *parts[2:])) or sum(x or 0 for x in parts) != r["total"]:
            text += f"<p>{_e(r['name'])} · 缺少可核对的缓存拆分。</p>"
            continue
        bars = "".join(f'<i class="{c}" style="width:{(x or 0) / top * 100:.5f}%"></i>' for c, x in zip("abcd", parts))
        caption = "　".join(f"{label} {fmt(x)}" + (f"（{x/r['total']:.1%}）" if x else "")
                            for label, x in zip(("缓存读", "缓存写", "普通输入", "输出"), parts))
        text += f"<figure><b>{_e(r['name'])}　{fmt(r['total'])}</b><div class='bar'>{bars}</div><p>{caption}</p></figure>"
    return (f'<div class="box">{text}<small>各组使用相同刻度。不含缓存总量为普通输入加输出。'
            '平台总量另列，缺少缓存单价和费用时不能用 Token 倍数推算账单。</small></div>')


def _path(r: dict) -> str:
    labels = (("opencode", "OpenCode"), ("main", "主控"), ("expert", "专家"), ("consult", "会商"))
    role = " · ".join(f"{label} {fmt(r['calls'][key])}" for key, label in labels)
    parts = [f"<h3>{_e(r['name'])}　{grade(r['passed'])} · {_e(r['health'])}</h3>", f"<p>{role}</p>"]
    if r["has_trace"] and not r["native"]:
        parts += [f"<p><b>探查与交接</b>　探查 {fmt(r['opencode_steps'])} 步，状态 {_e(r['scout'])}。"
                  f"开局 {fmt(r['opening_regions'])} 区域，并发峰值 {fmt(r['opening_peak'])}，"
                  f"有效回复 {fmt(r['opening_replies'])}，有来源 {fmt(r['opening_evidence'])}。"
                  f"耗时 {fmt(r.get('opening_s'), ' 秒')}，消耗 {fmt(r['opening_tokens'])} Token，已包含在总量中。</p>",
                  f"<p><b>主控与收尾</b>　输出截断 {fmt(r['output_cutoffs'])} 次，纯推理截断 {fmt(r['reasoning_cutoffs'])} 次，"
                  f"恢复到动作 {fmt(r['resumed_after_cutoff'])} 次，申请的扩展上限 {fmt(r['extended_output'])}。"
                  f"精简历史 {fmt(r['focused_turns'])} 轮，限时收尾 {fmt(r['closing_turns'])} 轮，"
                  f"步数收尾 {fmt(r['step_closing_turns'])} 轮。两类收尾可能重叠。</p>",
                  f"<p><b>取证与核验</b>　检索 {fmt(r['retrievals'])} 次，重复 {fmt(r['repeat_retrievals'])} 次，"
                  f"登记引用 {fmt(r['retrieval_hits'])} 次，黑板核验 {fmt(r['reviewed_claims'])}/{fmt(r['board_claims'])}。"
                  "异常结束会影响最终引用登记。</p>"]
    if r["tail"]:
        parts.append(f"<p>末段工具顺序　{_e(' → '.join(r['tail']))}</p>")
        if r.get("tail_repeats"):
            parts.append(f"<p>其中有 {fmt(r['tail_repeats'])} 次读取或命令参数重复，需要结合文件有无变化判断。</p>")
    if r.get("last_change_step"):
        parts.append(f"<p>主控最后记录修改在第 {fmt(r['last_change_step'])} 步。</p>")
    parts.extend(f"<p>{_e(line)}</p>" for line in progress_facts(r))
    if fact := finish_fact(r):
        parts.append(f"<p>{_e(fact)}</p>")
    if r["milestones"]:
        marks = [f"{label} #{r['milestones'][key]}" for key, label in
                 (("edit", "修改"), ("test", "测试命令"), ("commit", "提交命令")) if key in r["milestones"]]
        parts.append(f"<p>保留轨迹中最近的事件　{' · '.join(marks)}。命令出现本身不能证明测试通过或提交成功。</p>")
    if proposals := proposal_facts(r["sources"].get("recording", {})):
        parts.append("<p>" + _e("".join(proposals)) + "</p>")
    if r["passed"] and r["failed"]:
        parts.append('<p class="warn">平台判题通过，但程序异常退出。已有产物可判分，不能据此认定程序正常完成交卷。</p>')
    if not r["native"]:
        if r.get("focus_after") in (1, 2):
            parts.append(f"<p>第 {r['focus_after']} 次近期纯推理截断后保持精简。恢复动作后、"
                         f"距上次截断不足 8 个有效动作时再次截断 {fmt(r.get('reasoning_relapses'))} 次。</p>")
        if any(r.get(k) is not None for k in ("stale_claims", "conflicting_claims", "expert_claims")):
            parts.append(f"<p>最终上下文保留的专家声明 {fmt(r.get('retained_claims'))}/{fmt(r.get('expert_claims'))}，"
                         f"黑板过期 {fmt(r.get('stale_claims'))} 条，冲突 {fmt(r.get('conflicting_claims'))} 条。"
                         "过期记录不能证明使用了过期结论。</p>")
        abilities = []
        for entry in r["abilities"]:
            value = "未启用" if not entry["enabled"] else (
                "未观测到" if entry["observed"] is None else f"记录 {entry['observed']} 次")
            abilities.append(f"{_e(entry['label'])} · {_e(value)}")
        parts.append("<p><b>八项关键技术</b>　" + "　/　".join(abilities) + "</p>"
                     "<small>启用状态来自方案；活动次数来自日志，含开局调用。未观测到不能证明该技术无效。</small>")
    return "<article>" + "".join(parts) + "</article>"


def _source(r: dict) -> str:
    src, fields = r["sources"], []
    for k in ("agent_log", "grade", "patch"):
        if k in src:
            fields.append(f"{k} 产物 {_e(src[k]['id'])}（{fmt(src[k]['bytes'])} 字节）")
    if info := src.get("recording"):
        loc = "、".join(map(str, info["positions"]))
        fields.append(f"{_e(info['source'])} 共 {info['rows']} 条，识别请求 {info['requests']} 条，"
                      f"可核对结束原因的响应 {info['responses']} 条，带用量 {info['metered']} 条，"
                      f"长度截断 {info['cutoffs']} 条，纯推理截断 {info['reasoning_only']} 条" +
                      (f"（从 1 起计，前 16 个位置以内列出 {loc}）" if loc else ""))
    else:
        fields.append("未取得可核对的逐轮实录，可能未归档、超出自动分析上限或本轮仅使用摘要")
    if not r["has_trace"]:
        fields.append("缺少有效终态轨迹，无法确认程序实际行为")
    if r["grades_conflict"]:
        fields.append("判题分组来源冲突，已隐藏分组统计")
    if src.get("resolved") is not None:
        fields.append(f"grade 记录 {grade(src['resolved'])}" + ("，与答题记录冲突" if r["verdict_conflict"] else ""))
    if not r["scores"]:
        fields.append("未能核实 f2p / p2p 分组，不从用例总数倒推")
    if r["subtype"]:
        fields.append(f"result.subtype = {_e(r['subtype'])}")
    if r["finish_event"]:
        fields.append(f"agent_log 最后一条结束事件为第 {_e(r['finish_event'])} 个带类型的事件")
    if r.get("evidence"):
        fields.append(f"report.json 中的诊断证据 {_e(r['evidence'])}")
    return (f"<article><b>{_e(r['name'])} · 平台 {_e(r['eid'])} · 答题 {_e(r['aid'])}</b>"
            f"<p>{'。'.join(fields)}。</p><small>程序计时取自 result.duration_ms，角色和窗口取自 result.ases，"
            "Token 采用做题日志摘要，平台计时取自答题记录。</small></article>")


def _action(a: dict, row: dict) -> str:
    model = (f"<p><b>本机模型假设</b>　{_e(a['hypothesis'])}</p><p>建议实验　{_e(a['experiment'])}</p>"
             if "hypothesis" in a else "")
    ref = row.get("evidence", "本组记录")
    if a.get("countercheck"):
        model += f"<p><b>反证检查</b>　{_e(a['countercheck'])}</p>"
    axis = f"<p>{_e(a['axis'])}</p>" if "axis" in a else ""
    risk = f"<p><b>风险</b>　{_e(a['risk'])}。</p>" if "risk" in a else ""
    return (f'<article><small>{_e(row["name"])} · {_e(ref)} · {_e(a["id"])}</small>'
            f'<h3><span class="tag">{_e(a["priority"])}</span>{_e(a["title"])}</h3>'
            f"{axis}<p><b>{_e(a['tech'])}</b>　<code>{_e(a['code'])}</code></p><p>{_e(a['observed'])}</p>"
            f"<p><b>单变量实验</b>　{_e(a['change'])}</p><p><b>验收</b>　{_e(a['verify'])}。</p>{risk}{model}</article>")


def _iteration(plan: dict) -> str:
    rows = "".join(f"<tr><td>{_e(axis['name'])}</td><td>{axis['questions']}</td>"
                   f"<td>{_e(axis['check'])}</td></tr>" for axis in plan["coverage"])
    top = ""
    if plan["proposals"]:
        first = plan["proposals"][0]
        a = first["action"]
        top = (f'<p><span class="tag">{_e(first["stage"])}</span><b>{_e(a["axis"])} · {_e(a["title"])}</b></p>'
               f'<p>{_e(a["change"])}</p>')
    return ('<h2 id="iteration">下一轮优先复核什么</h2><div class="box">' + top +
            f'<p>{_e(plan["scope"])}{_e(plan["policy"])}</p><p>{_e(plan["gate"])}</p></div>'
            '<div class="box scroll"><table><thead><tr><th>核心竞争力与支撑</th><th>出现信号的题数</th>'
            f'<th>核对依据</th></tr></thead><tbody>{rows}</tbody></table>'
            '<small>同题多轮只计一次。0 表示没有观察到对应信号，不能证明能力有效或无效。</small></div>')


def render(diagnosis: dict) -> bytes:
    report = diagnosis["performance"]
    panels = report["panels"]
    nav, body = [], []
    for i, panel in enumerate(panels, 1):
        rows, ratios = panel["rows"], panel["ratios"]
        label = f"{_e(panel['task'])} · 第 {_e(panel['rep'])} 轮"
        if len(panels) == 1:
            nav.extend(f'<a href="#{key}-1">{text}</a>' for key, text in (
                ("task", "核心结论"), ("metrics", "指标对比"), ("tokens", "Token 拆解"), ("path", "执行链路"),
                ("actions", "优化建议"), ("sources", "证据与范围")))
        else:
            nav.append(f'<a href="#task-{i}">{label}</a>')
        body += [f'<h2 id="task-{i}">{label}</h2>', _headline(rows, ratios),
                 '<div class="box">' + "".join(f"<p>{_e(t)}</p>" for t in panel["notes"])]
        for a in panel["actions"][:2]:
            body.append(f"<p><b>{_e(a['priority'])} · {_e(a['tech'])}</b>　{_e(a['observed'])}</p>")
        if not panel["notes"] and not panel["actions"]:
            body.append("<p>暂无可核实的性能归因。请结合程序终态与证据明细复查。</p>")
        body += ['</div>', f'<h2 id="metrics-{i}">核心指标</h2>', _bars(rows, ratios), _table(rows, ratios),
                 '<p class="note">平台耗时覆盖范围更广。API 为并发请求累计时长，可能超过程序用时。— 表示记录不足。</p>',
                 f'<h2 id="tokens-{i}">Token 构成</h2>', _composition(rows), f'<h2 id="path-{i}">执行链路与耗时</h2>',
                 *map(_path, rows), f'<h2 id="actions-{i}">按关键技术安排优化</h2>']
        owners = {row["index"]: row for row in rows}
        for a in panel["actions"]:
            body.append(_action(a, owners[a["index"]]))
        if not panel["actions"]:
            body.append("<p>没有足够的证据推荐调整 ASES 机制。</p>")
        body.extend([f'<h2 id="sources-{i}">证据与记录范围</h2>', *map(_source, rows)])
    if plan := report.get("iteration"):
        nav.append('<a href="#iteration">下一轮迭代</a>')
        body.append(_iteration(plan))
    if diagnosis.get("findings"):
        body.append("<h2>判题与执行问题复查</h2>")
    for item in diagnosis.get("findings", []):
        title = "已确认" if item.get("confirmed") else "待验证"
        ids = ", ".join(item["evidence_ids"])
        body.append(f"<article><b>{title} · {_e(ids)} · {_e(item['title'])}</b>"
                    f"<p>{_e(item['hypothesis'])}</p><p>{_e(item['suggestion'])}</p></article>")
    simulated = "含模拟记录" if any(r["simulated"] for p in panels for r in p["rows"]) else "本机后台分析"
    html = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>ASES 评测诊断报告</title><style>{_STYLE}</style></head><body><main>
<header><small>ASES　 /　{simulated}　 /　{_e(report['created_at'][:10])} UTC</small>
<h1>{_e(report['title'])} · 性能与执行诊断</h1><p>{_e(report['suite'])}　·　{_e(report['model'])}</p>
<p>{_e(diagnosis.get('summary'))}</p></header><nav>{''.join(nav)}</nav>
<p class="note">展开 {len(panels)}/{report['available']} 个题目与轮次组合。{_e(diagnosis.get('note'))}
各组窗口可能不同，单题结果不能推断总体成功率。日志实录与角色计量口径不同，模型请求不跨来源累加。</p>
{''.join(body)}<h2>复测与回退条件</h2><article>固定题目、版本与模型，每次只改变一项。
先同题多轮验证，再扩到多题并报告配对置信区间。补做相同窗口对照，分离编排与窗口影响。
同时检查平台通过率、正常退出率、非缓存用量与耗时。判题或回归退化时撤销该项改动。
估计开销可能重叠，不能相加为预期收益。代码位置指向当前仓库，旧任务请核对当时版本。</article>
</main></body></html>"""
    return html.encode("utf-8", errors="replace")
