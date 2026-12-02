const groups = ['C', 'B', 'B0', 'A', 'C1'];
const groupInfo = {
  C: ['实验组 C', 'ASES · 小窗'], B: ['对照组 B', 'Pi · 大窗'], B0: ['对照组 B0', '整仓单次 · 大窗'],
  A: ['参照组 A', 'Pi · 小窗'], C1: ['消融组 C1', 'ASES 去掉辅助 Agent · 小窗'],
};
const taskInfo = {
  T1: '局部修复', T2: '链式问答', T3: '跨模块修改', T4: '跨模块修复', T6: '全仓审计',
  R4: '真实仓库修复', R6: '真实仓库定位',
};
const runStatus = {
  pass: ['✓', '通过'], fail: ['✗', '未通过'], infra: ['!', '基础设施故障'], ungraded: ['·', '未评分'],
  error: ['!', '运行失败'], queued: ['·', '排队中'], running: ['…', '运行中'], completed: ['✓', '已完成'],
  failed: ['!', '运行失败'], cancelling: ['…', '正在取消'], cancelled: ['·', '已取消'], budget_exhausted: ['!', '预算熔断'],
};
const callStates = {delivered: '成功交付', rejected: '超窗拒绝', unmetered: '未计量', error: '请求错误'};
const icons = {
  map: ['▤', '地图'], ask_region: ['◎', '问区域'], read_symbol: ['⌖', '读符号'], grep: ['⌕', '搜索'],
  callers: ['↶', '查调用方'], impact: ['↶', '查影响面'], calc: ['∑', '计算'], sweep: ['⇶', '全区遍历'],
  list_regions: ['▦', '列区域'], delegate: ['⇢', '委派'], replace: ['↔', '精确替换'],
  run_tests: ['◇', '跑测试'], done: ['✓', '完成修改'], answer: ['✓', '作答'], invalid: ['!', '无效动作'],
  read_file: ['⌖', '读文件'], list_files: ['▦', '列文件'], create_file: ['+', '新建文件'],
  pi_start: ['⇢', '启动 Pi'], pi_end: ['·', 'Pi 退出'], workspace: ['▤', '准备工作区'],
};
const qaTypes = ['T2', 'T6', 'R6'];

function callTable(run) {
  const details = element('details');
  details.append(element('summary', '账本调用明细'));
  const scroll = element('div', undefined, 'call-table');
  const table = element('table');
  const head = table.createTHead().insertRow();
  for (const label of ['调用序号', '输入 + 输出 token', '状态']) {
    const th = element('th', label);
    th.scope = 'col';
    head.append(th);
  }
  const body = table.createTBody();
  for (const [index, tokens, state] of run.series) {
    const row = body.insertRow();
    for (const text of [number.format(index), tokens === null ? '—' : number.format(tokens), callStates[state]]) {
      row.insertCell().textContent = text;
    }
  }
  scroll.append(table);
  details.append(scroll);
  return details;
}

function disclosure(label, text, className = 'case-disclosure') {
  const details = element('details', undefined, className);
  details.append(element('summary', label), element('pre', text));
  return details;
}

function testResult(test) {
  if (test.timed_out) return '测试超时';
  if (test.exit_code === null) return '无退出码';
  return `测试退出码 ${test.exit_code}`;
}

function reportDetails(report) {
  const detail = document.createDocumentFragment();
  if (report.baseline) {
    detail.append(disclosure('原始仓库 · ' + testResult(report.baseline), report.baseline.output, 'card case-disclosure'));
  }
  const {cost_c_over_b: cost, seconds_c_over_b: time} = report.ratios;
  const ratios = [cost !== null && `费用 C/B ${cost.toFixed(2)}×`,
                  time !== null && `耗时 C/B ${time.toFixed(2)}×`].filter(Boolean);
  if (ratios.length) detail.append(element('p', ratios.join(' · '), 'note'));
  return detail;
}

function runCard(group, run, ratio, collapseAnswer = false) {
  const [title, role] = groupInfo[group];
  const row = element('article', undefined, 'card group-card');
  row.dataset.group = group;
  const head = element('div', undefined, 'group-head');
  head.append(element('h3', title));
  if (run) head.append(element('span', runStatus[run.status].join(' '), 'run-status ' + run.status));
  const windowSize = run?.window ?? (group === 'B' || group === 'B0' ? ratio.big : ratio.small);
  row.append(head, element('p', role + ' · ' + number.format(windowSize) + ' token', 'group-role'));
  if (!run) {
    row.append(quiet('本题无该组的运行记录'));
    return row;
  }

  const pending = ['running', 'queued'].includes(run.status);
  if (!pending && run.answer !== undefined) {
    if (!run.answer) row.append(quiet('无可展示的最终答复'));
    else if (collapseAnswer) row.append(disclosure('最终答复', run.answer));
    else row.append(element('p', run.answer, 'answer-line'));
  }
  if (run.error) row.append(element('p', run.error, 'launch-error'));
  const stats = element('dl', undefined, 'run-stats');
  for (const [label, value] of [
    ['调用次数', number.format(run.calls)], ['费用（USD）', '$' + run.usd.toFixed(4)],
    ['耗时', number.format(Math.round(run.seconds * 10) / 10) + ' 秒'],
  ]) {
    const field = element('div');
    field.append(element('dt', label), element('dd', value));
    stats.append(field);
  }
  row.append(stats);
  const maximum = run.max_delivered === null ? '—' : number.format(run.max_delivered);
  const check = {true: ' · 窗口内', false: ' · 超窗'}[run.window_compliant] || '';
  const meterLabel = element('label', `最大已计量交付 ${maximum} / ${number.format(run.window)} token${check}`, 'run-meter');
  if (run.max_delivered !== null) {
    const meter = element('meter');
    meter.min = 0;
    meter.max = run.window;
    meter.value = Math.min(run.window, run.max_delivered);
    meterLabel.append(meter);
  }
  row.append(meterLabel);
  if (run.unmetered) row.append(quiet(`未计量 ${run.unmetered} 次，窗口审计信息不全。`));

  if (run.chart) {
    // SVG is generated by chart_svg from numeric ledger fields. Artifact text uses textContent.
    const chart = new DOMParser().parseFromString(run.chart, 'image/svg+xml').documentElement;
    row.append(chart, callTable(run));
    if (run.series.length < run.call_count) {
      row.append(quiet(`调用图展示 ${run.series.length} / ${run.call_count} 次（账本采样）。`));
    }
    if (run.calls !== run.call_count) {
      row.append(quiet(`账本找到 ${run.call_count} 次，运行记录为 ${run.calls} 次。`));
    }
  } else {
    row.append(quiet(pending ? '等待调用记录' : run.call_count ? '快照省略了逐调用图。' : '缺少该次运行的账本明细。'));
  }
  if (run.test) row.append(disclosure(testResult(run.test), run.test.output));
  if (run.diff_stat || run.diff) {
    const changed = run.files_changed_count ?? run.files_changed?.length ?? 0;
    row.append(disclosure(`${changed} 个文件有改动${run.diff_truncated ? ' · 差异已截断' : ''}`,
                          [run.diff_stat, run.diff].filter(Boolean).join('\n\n')));
  }
  if (run.skipped_files?.length) row.append(disclosure(`${run.skipped_files.length} 个文件未进入整仓提示`, run.skipped_files.join('\n')));
  return row;
}

function traceView(run) {
  const fragment = document.createDocumentFragment();
  if (!run || (run.map_tokens === null && !run.trace.length)) {
    fragment.append(quiet(run?.trace_count ? '快照省略了此运行的轨迹。' : '该次运行没有 C 的轨迹记录。'));
    return fragment;
  }
  const steps = element('ol', undefined, 'card trace-list');
  const rows = run.map_tokens === null ? [] : [{step: '起始', action: 'map', detail: `地图估算 ${number.format(run.map_tokens)} token`}];
  for (const {step, action, detail} of [...rows, ...run.trace]) {
    const [icon, label] = icons[action] || ['·', '其它动作'];
    const li = element('li');
    const mark = element('span', icon, 'trace-icon');
    mark.setAttribute('aria-hidden', 'true');
    li.append(element('span', step, 'trace-step'), mark, element('strong', label), element('code', detail));
    steps.append(li);
  }
  fragment.append(steps);
  if (run.trace.length < run.trace_count) {
    fragment.append(quiet(`轨迹展示 ${run.trace.length} / ${run.trace_count} 个记录动作。`));
  }
  return fragment;
}

function takeaway(task, runs) {
  function outcome(run) {
    if (run.audit_counts) {
      const [missed, extra] = run.audit_counts;
      if (missed || extra) return [missed && `漏报 ${missed} 项`, extra && `多报 ${extra} 项`].filter(Boolean).join('、');
    }
    if (run.status !== 'pass') return runStatus[run.status][1];
    if (['T6', 'R6'].includes(task.type) && Array.isArray(task.truth)) {
      return `找全 ${task.truth.length} ${task.type === 'T6' ? '处违规' : '处变异'}`;
    }
    return qaTypes.includes(task.type) ? '答对' : '通过测试';
  }
  const text = runs.map(run => {
    const tokens = run.max_delivered === null ? '' : `，最大已计量交付 ${number.format(run.max_delivered)} token`;
    return `${run.group} ${outcome(run)}（${number.format(run.calls)} 次调用${tokens}）`;
  });
  return text.join('，') + '。';
}

function mountComparison(sets, jobs, exportReduced) {
  const ratio = byId('ratio-picker');
  const task = byId('case-picker');
  const repeat = byId('repeat-picker');
  const browser = byId('case-browser');
  const empty = byId('comparison-empty');
  const extras = byId('extra-groups');
  const truth = byId('case-truth');
  const reportDetailsBox = byId('case-report-details');
  const fromLaunch = () => ratio.value === 'launched';

  function options(select, values, selected) {
    select.replaceChildren(...values.map(([value, label]) => {
      const option = element('option', label);
      option.value = value;
      return option;
    }));
    select.disabled = !values.length;
    if (selected !== undefined) select.value = selected;
  }

  function drawTask() {
    const set = sets[ratio.value];
    const launched = fromLaunch();
    const selected = launched ? jobs[task.value] : set?.tasks[task.value];
    browser.hidden = !selected;
    empty.hidden = Boolean(selected);
    empty.textContent = launched ? '暂无已完成的发起任务' : emptyText;
    if (!selected) return;

    const prompt = byId('case-prompt');
    prompt.querySelector('pre').textContent = selected.prompt || '快照省略了题面。';
    truth.hidden = launched;
    reportDetailsBox.hidden = !launched;
    if (launched) {
      byId('case-takeaway').textContent = selected.takeaway;
      reportDetailsBox.replaceChildren(reportDetails(selected));
      byId('primary-groups').replaceChildren(...selected.groups.map(run => runCard(run.group, run, selected, true)));
      byId('case-trace').replaceChildren(traceView(selected.groups.find(run => run.group === 'C')));
      extras.hidden = true;
      return;
    }

    const runs = selected.attempts.filter(run => run.repeat === Number(repeat.value));
    const byGroup = new Map(runs.map(run => [run.group, run]));
    const truthLabel = {T2: '标准答案', T6: '违规集合', T3: '参考改动函数'}[selected.type] || '变异函数';
    truth.replaceChildren(element('strong', truthLabel),
                          element('code', Array.isArray(selected.truth) ? selected.truth.join(' · ') : selected.truth ?? '未记录'));
    const basic = ['C', 'B'];
    if (qaTypes.includes(selected.type) && byGroup.has('B0')) basic.push('B0');
    byId('primary-groups').replaceChildren(...basic.map(group => runCard(group, byGroup.get(group), set)));
    const additional = ['A', 'C1'].filter(group => byGroup.has(group));
    extras.hidden = !additional.length;
    extras.querySelector('div').replaceChildren(...additional.map(group => runCard(group, byGroup.get(group), set)));
    const primaryRuns = basic.map(group => byGroup.get(group)).filter(Boolean);
    byId('case-takeaway').textContent = takeaway(selected, primaryRuns.length ? primaryRuns : runs);
    byId('case-trace').replaceChildren(traceView(byGroup.get('C')));
  }

  function chooseTask() {
    const selected = sets[ratio.value]?.tasks[task.value];
    const repeats = [...new Set(selected?.attempts.map(run => run.repeat))].sort((a, b) => a - b);
    options(repeat, repeats.map(n => [n, `第 ${n + 1} 次`]));
    byId('repeat-field').hidden = repeats.length < 2;
    byId('case-prompt').open = false;
    extras.open = false;
    drawTask();
  }

  function chooseRatio() {
    if (fromLaunch()) {
      options(task, jobs.map((job, i) => {
        const date = new Date(job.finished_at * 1000).toLocaleString('zh-CN');
        return [i, `${job.source || job.id} · ${runStatus[job.status][1]} · ${date}`];
      }));
      chooseTask();
      return;
    }
    const set = sets[ratio.value];
    const available = new Set(set?.tasks.flatMap(item => item.attempts.map(run => run.group)));
    const taskLabels = set?.tasks.map((item, i) => {
      const results = groups.filter(group => available.has(group)).map(group => {
        const attempts = item.attempts.filter(run => run.group === group);
        const glyphs = [...new Set(attempts.map(run => runStatus[run.status][0]))];
        return group + ' ' + (glyphs.join('/') || '—');
      });
      return [i, `${item.id} · ${item.type} ${taskInfo[item.type] || ''} · K=${item.k} · ${results.join(' ')}`];
    }) || [];
    const featured = set?.id === 'R2' ? set.tasks.findIndex(item => item.type === 'T6') : -1;
    options(task, taskLabels, featured >= 0 ? featured : taskLabels[0]?.[0]);
    chooseTask();
  }

  const ratioLabels = sets.map((item, i) => [i, `${item.id === 'H' ? 'held-out' : item.id} · ${item.label}`]);
  ratioLabels.push(['launched', '发起的任务']);
  const preferred = sets.findIndex(item => item.id === 'R2' && item.tasks.length);
  const firstAvailable = sets.findIndex(item => item.tasks.length);
  const initial = preferred >= 0 ? preferred : firstAvailable;
  options(ratio, ratioLabels, initial < 0 && jobs.length ? 'launched' : Math.max(0, initial));
  byId('comparison-export').hidden = !exportReduced;
  ratio.addEventListener('change', chooseRatio);
  task.addEventListener('change', chooseTask);
  repeat.addEventListener('change', drawTask);
  chooseRatio();
}
