const runStatus = {
  pass: ['✓', '通过'], fail: ['✗', '未通过'], infra: ['!', '运行服务故障'],
  ungraded: ['·', '未设置测试命令，需自行判断'],
  error: ['!', '运行失败'], queued: ['·', '排队中'], running: ['…', '运行中'], completed: ['✓', '已完成'],
  failed: ['!', '运行失败'], cancelling: ['…', '正在取消'], cancelled: ['·', '已取消'],
  budget_exhausted: ['!', '费用达到上限'], interrupted: ['!', '已中断'],
};
const actions = {
  expand: '展开目录', read: '按地址读原文',
  map: '看仓库地图', ask_region: '请区域专家阅读', read_symbol: '按名字读函数', grep: '全文搜索',
  callers: '查谁调用它', impact: '查改动影响面', calc: '精确计算', sweep: '全仓分头审计',
  list_regions: '翻区域目录', delegate: '交给编程助手', replace: '直接改代码', run_tests: '运行测试',
  answer: '作答', done: '完成', read_file: '读文件', invalid: '回复无法执行',
  list_files: '列出文件', create_file: '新建文件', pi_start: '启动编程助手 Pi',
  pi_end: '编程助手 Pi 结束', workspace: '准备仓库副本', assemble: '汇集仓库代码',
};

function disclosure(label, text, className = 'case-disclosure') {
  const details = element('details', undefined, className);
  details.append(element('summary', label), element('pre', text));
  return details;
}

function testResult(test) {
  if (test.timed_out) return '测试超时';
  if (test.exit_code == null) return '没有测试结果';
  return (test.success ?? (test.exit_code === 0)) ? '测试通过' : '测试未通过';
}

function reportDetails(report, free = false) {
  const detail = document.createDocumentFragment();
  if (report.baseline) {
    detail.append(disclosure('改动前的仓库 · ' + testResult(report.baseline), report.baseline.output, 'card case-disclosure'));
  }
  const {cost_c_over_b: cost, seconds_c_over_b: time} = report.ratios;
  const comparison = `${groupName('C')} 相对 ${groupName('B')}`;
  const ratios = [!free && cost != null && `费用为 ${cost.toFixed(2)} 倍`,
                  time != null && `耗时为 ${time.toFixed(2)} 倍`].filter(Boolean);
  if (ratios.length) detail.append(element('p', comparison + '，' + ratios.join('，') + '。', 'note'));
  return detail;
}

function runCard(run, round, {collapseAnswer = false, liveChart = false, free = false} = {}) {
  const row = element('article', undefined, 'card group-card');
  row.dataset.group = run.group;
  const head = element('div', undefined, 'group-head');
  const title = element('h4');
  title.append(namedLabel('groups', run.group));
  head.append(title, element('span', runStatus[run.status].join(' '), 'run-status ' + run.status));
  const window = run.window ?? capacity(run.group, round);
  row.append(head, element('p', windowPhrase(window), 'group-role'));

  const pending = ['running', 'queued'].includes(run.status);
  if (!pending && run.answer !== undefined) {
    if (!run.answer) row.append(quiet('没有记录最终答复'));
    else if (collapseAnswer) row.append(disclosure('最终答复', run.answer));
    else row.append(element('p', run.answer, 'answer-line'));
  }
  if (run.error) row.append(disclosure('查看运行错误', run.error));
  const stats = element('dl', undefined, 'run-stats');
  for (const [label, value] of [
    ['调用次数', number.format(run.calls)], ...(!free ? [['费用', money(run.usd)]] : []),
    ['耗时', decimals(run.seconds) + ' 秒'],
  ]) {
    const field = element('div');
    field.append(element('dt', label), element('dd', value));
    stats.append(field);
  }
  row.append(stats);
  const peak = run.max_delivered == null ? '—' : number.format(run.max_delivered);
  const check = {true: ' · 在窗口内', false: ' · 超过窗口'}[run.window_compliant] || '';
  const label = element('div', `单次最大用量 ${peak} / ${number.format(window)} token${check}`, 'run-meter');
  if (run.max_delivered != null) label.append(buildMeter(run.max_delivered, window, '单次最大用量', round.small));
  row.append(label);
  if (run.unmetered) row.append(quiet(`有 ${run.unmetered} 次调用没有记录用量。`));

  if (liveChart && run.chart) {
    row.append(chartNode(run), callTable(run));
    if (run.series.length < run.call_count) row.append(quiet(`显示其中 ${run.series.length} / ${run.call_count} 次调用。`));
  } else if (liveChart) {
    row.append(quiet(pending ? '等待调用记录' : '没有逐次调用记录。'));
  }
  if (run.test) row.append(disclosure(testResult(run.test), run.test.output));
  if (run.diff_stat || run.diff) {
    const changed = run.files_changed_count ?? run.files_changed?.length ?? 0;
    row.append(disclosure(`${changed} 个文件有改动${run.diff_truncated ? ' · 仅显示部分改动' : ''}`,
                          [run.diff_stat, run.diff].filter(Boolean).join('\n\n')));
  }
  if (run.skipped_files?.length) row.append(disclosure(`${run.skipped_files.length} 个文件未发送给模型`, run.skipped_files.join('\n')));
  return row;
}

function sourceNotes(stats) {
  const notes = [];
  if (stats?.expansions != null && stats.unused_expansions != null) {
    notes.push(`总指挥展开了 ${stats.expansions} 次，其中 ${stats.unused_expansions} 次没用上。`);
  }
  if (stats?.retrievals != null && stats.retrieval_hits != null) {
    notes.push(`取回原文 ${stats.retrievals} 次，命中 ${stats.retrieval_hits} 次。`);
  }
  return notes;
}

function traceView(run) {
  const fragment = document.createDocumentFragment();
  for (const note of sourceNotes(run?.source_metrics)) fragment.append(quiet(note));
  if (!run || (run.map_tokens == null && !run.trace.length)) {
    fragment.append(quiet(run?.trace_count ? '页面省略了这次运行的操作记录。' : '这次运行没有操作记录。'));
    return fragment;
  }
  const steps = element('ol', undefined, 'trace-list');
  const rows = run.map_tokens == null ? [] : [
    {step: '开始', action: 'map', detail: `仓库地图大小 ${number.format(run.map_tokens)} token`},
  ];
  for (const {step, action, detail} of [...rows, ...run.trace]) {
    const li = element('li');
    const args = detail?.replace(new RegExp('^' + action.replace(/[^a-z_]/g, '') + ' '), '') || '';
    li.append(element('span', step, 'trace-step'), element('strong', actions[action] || '其他操作'),
              element('span', args.length > 136 ? args.slice(0, 135) + '…' : args, 'trace-args'));
    steps.append(li);
  }
  fragment.append(steps);
  if (run.trace.length < run.trace_count) {
    fragment.append(quiet(`显示其中 ${run.trace.length} / ${run.trace_count} 个操作。`));
  }
  return fragment;
}

function traceCards(runs) {
  return [...mainGroups, ...referenceGroups, ...legacyGroups]
    .map(group => runs.find(run => run.group === group && (run.trace_count || run.map_tokens != null)))
    .filter(Boolean)
    .map(run => {
      const card = element('article', undefined, 'card trace-card');
      const title = element('h4');
      title.append(namedLabel('groups', run.group));
      card.append(title, traceView(run));
      return card;
    });
}

function taskTakeaway(task, runs) {
  function outcome(run) {
    if (run.audit_counts) {
      const [missed, extra] = run.audit_counts;
      if (missed || extra) return [missed && `漏掉 ${missed} 项`, extra && `多报 ${extra} 项`].filter(Boolean).join('、');
    }
    if (run.status !== 'pass') return runStatus[run.status][1];
    if (['T6', 'R6'].includes(task.type) && Array.isArray(task.truth)) {
      return `找全 ${task.truth.length} ${task.type === 'T6' ? '处违规' : '个有错误的函数'}`;
    }
    if (run.test) return testResult(run.test);
    return glossary.task_types[task.type].kind === '问答' ? '答对' : '通过测试';
  }
  const ordered = [...runs].sort((a, b) => mainGroups.indexOf(a.group) - mainGroups.indexOf(b.group));
  return ordered.map(run => {
    const tokens = run.max_delivered == null ? '' : `，单次最大用量 ${number.format(run.max_delivered)} token`;
    return `${groupName(run.group)} ${outcome(run)}（${number.format(run.calls)} 次调用${tokens}）`;
  }).join('，') + '。';
}

function selectOptions(select, values, selected) {
  select.replaceChildren(...values.map(([value, label]) => {
    const option = element('option', label);
    option.value = value;
    return option;
  }));
  select.disabled = !values.length;
  if (selected !== undefined) select.value = selected;
}

function mountComparison(sets, jobs, exportReduced) {
  const picker = byId('round-cards');
  const task = byId('case-picker');
  const repeat = byId('repeat-picker');
  const jobPicker = byId('launched-picker');
  const browser = byId('case-browser');
  const empty = byId('comparison-empty');
  const extras = byId('extra-groups');
  const legacy = byId('legacy-toggle');
  const truth = byId('case-truth');
  const reportDetail = byId('case-report-details');
  const replay = mountReplay();
  const rounds = new Map(snapshot.ratios.map(round => [round.id, round]));
  const caseSets = new Map(sets.map(set => [set.id, set]));
  const order = sets.filter(set => set.task_count || rounds.get(set.id)?.groups.length).map(set => set.id);
  if (jobs.length) order.push('launched');
  if (!order.length) {
    byId('round-picker').hidden = byId('round-context').hidden = byId('case-controls').hidden = true;
    byId('comparison-export').hidden = true;
    empty.textContent = '这份报告没有收录逐题结果或仓库任务。新提交的任务请在「评测任务」的「任务历史」中查看。';
    return;
  }
  let traceRuns = [];
  let id = sets.find(set => set.tasks.length)?.id ?? (jobs.length ? 'launched' : order[0]);
  const fromLaunch = () => id === 'launched';
  const selectedJob = () => jobs[jobPicker.value];

  function drawTraces() {
    const showMore = extras.open || byId('replay-extra').open;
    const traces = traceCards(traceRuns.filter(run => showMore || !referenceGroups.includes(run.group)));
    byId('case-trace').replaceChildren(...(traces.length ? traces : [quiet('没有收录这道题的解题步骤。')]));
  }

  function drawTask() {
    const launched = fromLaunch();
    const set = caseSets.get(id);
    const selected = launched ? selectedJob() : set?.tasks[task.value];
    browser.hidden = !selected;
    empty.hidden = Boolean(selected);
    empty.textContent = exportReduced
      ? '这份报告精简了逐题记录，可在汇总统计中查看已有成绩。' : '这轮实验没有收录逐题记录，请选择其他实验。';
    replay.stop();
    if (!selected) return;

    const prompt = byId('case-prompt');
    prompt.querySelector('pre').textContent = selected.prompt || '页面省略了题目原文。';
    reportDetail.hidden = !launched;
    const type = launched ? taskType(selected.mode) : selected.type;
    const name = namedLabel('task_types', type);
    const description = element('span', glossary.task_types[type].explain, 'note');
    truth.replaceChildren(name, description);
    if (!launched) {
      const truthLabel = {T2: '标准答案', T6: '应找出的违规函数', T3: '应修改的函数'}[type] || '预先改动的函数';
      const details = element('div', undefined, 'case-expected');
      details.append(element('strong', truthLabel),
                     element('code', Array.isArray(selected.truth) ? selected.truth.join(' · ') : selected.truth ?? '未记录'));
      truth.append(details);
    } else {
      reportDetail.replaceChildren(reportDetails(selected));
    }

    const runs = launched ? selected.groups : selected.attempts.filter(run => run.repeat === Number(repeat.value));
    const primary = runs.filter(run => mainGroups.includes(run.group));
    const visible = legacy.checked ? runs : runs.filter(run => !legacyGroups.includes(run.group));
    const summary = byId('case-takeaway');
    summary.textContent = primary.length ? taskTakeaway({type, truth: selected.truth}, primary) : '';
    summary.hidden = !summary.textContent;
    const render = run => runCard(run, launched ? selected : set, {collapseAnswer: launched});
    renderGroups(byId('primary-groups'), mainGroups, runs, render);
    renderGroups(extras, referenceGroups, runs, render);
    renderGroups(byId('legacy-groups'), legacyGroups, visible, render);
    traceRuns = visible;
    drawTraces();
    replay.draw(visible);
    refreshTerms();
  }

  function chooseTask() {
    const selected = caseSets.get(id)?.tasks[task.value];
    const repeats = [...new Set(selected?.attempts.map(run => run.repeat))].sort((a, b) => a - b);
    selectOptions(repeat, repeats.map(n => [n, `第 ${n + 1} 次`]));
    byId('repeat-field').hidden = repeats.length < 2;
    byId('case-prompt').open = false;
    extras.open = false;
    byId('replay-extra').open = false;
    drawTask();
  }

  function drawRound() {
    drawOverview(fromLaunch() ? selectedJob() && launchedOverview(selectedJob()) : rounds.get(id), legacy.checked);
    refreshTerms();
  }

  function chooseRound() {
    const launched = fromLaunch();
    const info = glossary.rounds[id];
    byId('round-context').textContent = info.question + info.explain;
    byId('launched-picker-label').hidden = !launched || !jobs.length;
    byId('case-controls').hidden = launched || !caseSets.get(id)?.tasks.length;
    byId('case-title').textContent = launched ? '仓库任务详情' : '逐题查看答案';
    byId('overview-title').textContent = launched ? '各组结果与用量' : '各组成绩与用量';
    legacy.checked = false;
    byId('overview-extra').open = false;
    const set = caseSets.get(id);
    const tasks = set?.tasks ?? [];
    const mark = (item, group) => {
      const runs = item.attempts.filter(run => run.group === group && run.status !== 'infra');
      return runs.length ? `${groupName(group)} ${runs.every(run => run.status === 'pass') ? '✓' : '✗'}` : '';
    };
    selectOptions(task, tasks.map((item, i) => [i, [`${glossary.task_types[item.type].name} · ${item.id}`,
      ...mainGroups.map(group => mark(item, group)).filter(Boolean)].join('  ·  ')]));
    // Start with a disagreement, whichever method passed.
    const disagreement = tasks.findIndex(item => {
      const outcomes = item.attempts.filter(run => mainGroups.includes(run.group) && run.status !== 'infra');
      return outcomes.some(run => run.status === 'pass') && outcomes.some(run => run.status === 'fail');
    });
    if (tasks.length) task.value = String(Math.max(0, disagreement));
    drawRound();
    chooseTask();
  }

  selectOptions(jobPicker, jobs.map((job, i) => {
    const date = new Date(job.finished_at * 1000).toLocaleString('zh-CN');
    return [i, `${job.source || job.id} · ${runStatus[job.status][1]} · ${date}`];
  }));
  picker.replaceChildren(...order.map(code => {
    const name = glossary.rounds[code].name;
    const count = code === 'launched' ? jobs.length + ' 份' : caseSets.get(code).task_count + ' 题';
    const card = element('label', undefined, 'card round-card');
    const title = element('span', undefined, 'round-title');
    const input = element('input');
    input.type = 'radio';
    input.name = 'portal-round';
    input.value = code;
    input.checked = code === id;
    input.setAttribute('aria-label', glossary.rounds[code].name);
    input.addEventListener('change', () => { id = code; chooseRound(); });
    title.append(input, element('span', name));
    card.append(title, element('small', count, 'round-explain'));
    return card;
  }));
  byId('comparison-export').hidden = !exportReduced;
  legacy.addEventListener('change', () => { drawRound(); drawTask(); });
  extras.addEventListener('toggle', drawTraces);
  byId('replay-extra').addEventListener('toggle', drawTraces);
  jobPicker.addEventListener('change', () => { drawRound(); chooseTask(); });
  task.addEventListener('change', chooseTask);
  repeat.addEventListener('change', drawTask);
  chooseRound();
}
