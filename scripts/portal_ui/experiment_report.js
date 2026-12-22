// Use the local report for replay. Shared feedback keeps the pairing without platform identifiers.
function experimentFeedback(job) {
  const {experiment: plan, experiment_metrics: results, diagnosis = {}} = job;
  const aliases = new Map(job.tasks.map(({task}, i) => [task, 'T' + (i + 1)]));
  const alias = task => aliases.get(task) ?? 'unknown';
  return {
    experiment: plan.key, model: 'myai/M', usage: job.suite_note, progress: job.progress,
    simulated: results.check?.simulated ?? results.comparisons.some(item => item.simulated),
    check: results.check,
    formal: plan.formal, repeats: plan.repeats, method: results.method, revision: plan.revision,
    capacity: plan.capacity, requested_window: plan.requested_window, opencode_version: plan.opencode_version,
    baseline_verified: plan.baseline_verified,
    arms: job.arms.map(arm => ({
      key: plan.arms[arm.index].key, window: plan.arms[arm.index].window, opencode: plan.arms[arm.index].opencode,
      time_limit_s: plan.arms[arm.index].time_limit_s,
      abilities: arm.abilities, stats: arm.stats, uses: arm.uses,
      rounds: arm.rounds.map(({rep, status}) => ({rep, status})),
    })),
    comparisons: results.comparisons.map(({paired, win_tasks, loss_tasks, ...stats}) => ({
      ...stats, win_tasks: win_tasks.map(alias), loss_tasks: loss_tasks.map(alias),
      paired: paired.map(({task, rep, left, right}) => ({
        task: alias(task), rep, left: left.passed, right: right.passed,
        left_diagnostics: left.diagnostics, right_diagnostics: right.diagnostics,
      })),
    })),
    metrics: results.metrics,
    tasks: job.tasks.map(({task, cells}) => ({
      task: alias(task), results: cells.map(({passed, graded, runs}) => [passed, graded, runs]),
    })),
    result_columns: ['passed', 'graded', 'runs'],
    diagnosis: {
      status: diagnosis.status, source: diagnosis.source,
      summary: diagnosis.summary, total_failures: diagnosis.total_failures,
      evidence: diagnosis.evidence?.map(({id, task, arm, rep, passed, facts}) =>
        ({id, task: alias(task), arm, rep, passed, facts})), findings: diagnosis.findings,
    },
  };
}

function downloadExperimentFeedback(job) {
  downloadEvalJson(`ases-feedback-${job.experiment.key}.json`, experimentFeedback(job));
}

function downloadEvalJson(filename, value) {
  const data = JSON.stringify(value, null, 2);
  const link = element('a');
  link.download = filename;
  link.href = URL.createObjectURL(new Blob([data], {type: 'application/json'}));
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}

function analysisPicker(job, request, reload) {
  const {experiment: plan, diagnosis} = job;
  const rulesOption = !plan.inferhub && plan.key === 'smoke';
  const previous = diagnosis.requested_model ?? (rulesOption ? '#rules' :
    diagnosis.attempted_model || diagnosis.model || plan.analysis_model);
  const panel = element('div', undefined, 'analysis-picker');
  panel.id = 'experiment-analysis-picker';
  panel.hidden = true;
  const select = element('select');
  select.id = 'experiment-analysis-model';
  const label = element('label', '分析模型');
  label.htmlFor = select.id;
  const custom = element('input');
  custom.type = 'text';
  custom.maxLength = 256;
  custom.autocomplete = 'off';
  custom.placeholder = '输入 InferHub 模型 ID';
  custom.setAttribute('aria-label', '手动输入分析模型 ID');
  const message = element('p', undefined, 'note');
  message.setAttribute('aria-live', 'polite');
  const error = element('p', undefined, 'launch-error');
  error.setAttribute('role', 'alert');
  error.hidden = true;
  const sync = () => {
    custom.hidden = select.value !== '#manual';
    submit.disabled = select.disabled || (!custom.hidden && !custom.value.trim());
  };
  const refresh = button('刷新列表', load);
  const submit = button('开始分析', async () => {
    const value = custom.hidden ? select.value : custom.value.trim();
    const body = select.value === '#rules' ? {} : {analysis_model: value};
    error.hidden = true;
    submit.disabled = select.disabled = refresh.disabled = custom.disabled = true;
    submit.textContent = '正在提交…';
    try {
      await request(`/api/eval/experiments/${job.id}/diagnose`, body);
      submit.textContent = '已提交，等待更新…';
      await reload();
    } catch (exc) {
      error.textContent = launchErrorText(exc);
      error.hidden = false;
      submit.disabled = select.disabled = refresh.disabled = custom.disabled = false;
      submit.textContent = '开始分析';
    }
  });
  submit.id = 'experiment-analysis-start';
  async function load() {
    if (refresh.disabled) return;
    const selected = select.options.length ? select.value : previous || '';
    refresh.disabled = select.disabled = submit.disabled = true;
    message.textContent = '正在读取本机 InferHub 模型列表…';
    error.hidden = true;
    let models = [];
    try {
      const response = await request('/api/eval/analysis-models');
      models = response.models;
      message.textContent = '只分析已有记录，不会更改答题模型、重新下发或判题。';
    } catch (exc) {
      message.textContent = '可以手动输入模型 ID，或确认本机代理可用后刷新列表。';
      error.textContent = '读取分析模型失败。' + exc.message;
      error.hidden = false;
    }
    select.replaceChildren(new Option('自动选择（列表第一项）', ''));
    for (const name of models) select.add(new Option(name, name));
    if (selected && !selected.startsWith('#') && !models.includes(selected))
      select.add(new Option(selected + '（未在列表中）', selected));
    select.add(new Option('手动输入模型 ID…', '#manual'));
    if (rulesOption) select.add(new Option('仅本机规则', '#rules'));
    select.value = selected || (models.length ? '' : '#manual');
    refresh.disabled = select.disabled = false;
    sync();
  }
  select.addEventListener('change', () => {
    sync();
    if (!custom.hidden) custom.focus();
  });
  custom.addEventListener('input', sync);
  const row = element('div', undefined, 'analysis-model-row');
  row.append(label, select, custom, refresh, submit);
  panel.append(row, error, message);
  const toggle = button('重新分析', () => {
    panel.hidden = !panel.hidden;
    toggle.setAttribute('aria-expanded', String(!panel.hidden));
    toggle.textContent = panel.hidden ? '重新分析' : '收起选择';
    if (!panel.hidden && !select.options.length) load();
  });
  toggle.id = 'experiment-redo';
  toggle.setAttribute('aria-controls', panel.id);
  toggle.setAttribute('aria-expanded', 'false');
  return {toggle, panel};
}

function renderExperimentReport(job, choose, detail, request, reload) {
  const {experiment: plan, experiment_metrics: results, diagnosis} = job;
  const wantsModel = plan.inferhub || diagnosis?.requested_model != null;
  const name = index => plan.arms[index].name;
  const rate = value => value == null ? '—' : `${decimals(value * 100, 2)}%`;
  const points = value => value == null ? '—' : `${value > 0 ? '+' : ''}${decimals(value * 100, 2)}`;
  const interval = item => item.ci ? `[${item.ci.map(points).join(', ')}]` : job.finished_at ? '样本不足' : '待估计';
  const north = results.comparisons.find(row => row.key === 'north');
  const primary = north ?? results.comparisons[0];
  const single = Boolean(north) || results.comparisons.length === 1;
  const finished = job.arms.flatMap(arm => arm.rounds).filter(round =>
    ['done', 'partial', 'failed', 'aborted', 'agent_done'].includes(round.status)).length;
  const check = results.check;
  const reviewed = diagnosis?.status === 'ready';
  const pending = !job.finished_at || ['waiting', 'running'].includes(diagnosis?.status);
  const unknown = check?.runner_fault ? '已排除' : pending ? '等待中' : '未核实';
  const original = check?.runner_fault && job.arms[0].rounds[0].reads?.length === 1 ?
    job.arms[0].rounds[0].reads[0] : null;
  if (check?.preflight_blocked) {
    evalTiles([
      ['提交程序', '已拦截', '请核对上传的程序文件'], ['执行记录', '未启动', '未提交评测'],
      ['代码补丁', '无', '没有本次作答'], ['平台判题', '未判题', '未调用分析模型'],
    ]);
    return [];
  }
  if (plan.key === 'smoke' && primary?.single_task) {
    const {arms, overlap_seconds: overlap, span_seconds: span, platform_token_ratio: platformRatio,
      trace_token_ratio: traceRatio, uncached_token_ratio: uncachedRatio} = primary.single_task;
    const failed = arms.some(cell => cell?.execution_failed);
    const ratio = value => value == null ? '—' : decimals(value, 2) + '×';
    const seconds = value => value == null ? '—' : decimals(value, 1) + ' 秒';
    const count = value => value == null ? '—' : number.format(value);
    const verdict = (cell, arm) => {
      if (arm.rounds.some(r => r.runner_fault)) return '已排除';
      if (arm.rounds.some(r => r.delivery?.blocked)) return '未提交';
      if (cell?.passed === true) return '通过';
      if (cell?.startup_code) return '启动失败';
      if (cell?.scout_timeout_s) return '探查超时';
      if (cell?.platform_timeout) return '平台标记超时';
      if (cell?.sigterm) return '收到 SIGTERM';
      if (cell?.exit_124) return '退出码 124';
      if (cell?.execution_failed) return '执行异常';
      return cell ? (cell.passed ? '通过' : '未通过') : job.finished_at ? '未核实' : evalStatus(arm.status);
    };
    const basis = primary.simulated ? '模拟数据' : primary.pairs ? 'ASES ÷ OpenCode' : failed ? '本轮不可比' : '等待有效配对';
    const metricBasis = (value, source) => value == null ? (primary.pairs ? '缺少同口径数据' : basis) : basis + ' · ' + source;
    const showingProgress = !job.finished_at && job.arms.some(arm => arm.rounds.some(r => r.live));
    evalTiles(showingProgress ? [] : [
      ...job.arms.map(arm => [name(arm.index), verdict(arms[arm.index], arm),
        primary.simulated ? '模拟数据' : arms[arm.index]?.passed && arms[arm.index].execution_failed ? evalExitNote(arms[arm.index]) :
          arms[arm.index]?.startup_code ? '未进入模型请求' :
          arms[arm.index]?.scout_timeout_s ? '探查限时 ' + arms[arm.index].scout_timeout_s + ' 秒' :
          arms[arm.index]?.sigterm ? (arms[arm.index]?.exit_124 ? '收到 SIGTERM · 退出码 124' : '程序收到终止信号') :
          arms[arm.index]?.platform_timeout ? (arms[arm.index]?.exit_124 ? '退出码 124' : '平台记录执行超时') :
          arms[arm.index]?.missing_log ? '平台未列出做题日志' :
          arms[arm.index]?.exit_124 ? '疑似外层超时' :
          arms[arm.index]?.window_ok ? '执行窗口已核实' : '执行窗口待核实']),
      ['Token 用量比', ratio(primary.token_ratio), metricBasis(primary.token_ratio, platformRatio != null ? '平台' : '日志含缓存')],
      ['耗时比', ratio(primary.time_ratio), metricBasis(primary.time_ratio, arms[0]?.seconds_source === 'platform' ? '平台计时' : '程序计时')],
    ]);
    const table = evalTable(['方案', '判题与执行', 'Token 用量', '耗时', '工具调用', '费用（美元）'], 'eval-plans');
    const timing = cell => {
      if (!cell) return '—';
      const values = [];
      if (cell.seconds_source === 'platform') values.push('平台 ' + seconds(cell.seconds));
      if (cell.duration_ms != null) values.push('程序 ' + count(cell.duration_ms) + ' 毫秒');
      else if (cell.seconds_source === 'trace') values.push('程序 ' + seconds(cell.seconds));
      if (cell.duration_api_ms != null) values.push('API ' + count(cell.duration_api_ms) + ' 毫秒');
      return values.length ? [values[0], ...values.slice(1).map(v => element('small', v))] : '—';
    };
    const measured = (value, source) => source === 'trace' ? [value, element('small', '据执行日志')] : value;
    const tokens = cell => {
      if (!cell?.platform_tokens && !cell?.trace_tokens) return measured(count(cell?.tokens), cell?.tokens_source);
      const platform = cell.platform_tokens && '平台 ' + count(cell.platform_tokens);
      const trace = cell.trace_tokens && '日志（含缓存）' + count(cell.trace_tokens);
      const uncached = cell.uncached_tokens != null && '日志（不含缓存）' + count(cell.uncached_tokens);
      const lines = (cell.tokens_source === 'trace' ? [trace, uncached, platform] : [platform, trace, uncached]).filter(Boolean);
      return [lines[0], ...lines.slice(1).map(v => element('small', v))];
    };
    for (const arm of job.arms) {
      const cell = arms[arm.index];
      const link = button(name(arm.index), () => choose('eval', arm.id, true), 'link-button');
      const round = arm.rounds[0];
      const delivery = round?.delivery;
      const receipt = round?.evaluation_id ? '平台编号 ' + round.evaluation_id :
        round?.registration_id ? '登记编号 ' + round.registration_id : '';
      const sync = delivery?.blocked ? (delivery.sync_retry || delivery.guard_rejected ? '平台未接收' : '未提交') :
        delivery?.controller_pair ? '准备两组程序并核验执行侧' :
        delivery?.controller_status === 'repaired' ? '已自动补包并核验下载' :
        delivery?.controller_status === 'verified' ? '执行侧下载核验通过' : delivery?.theseus_sync === true ?
        (delivery.sync_retry ? '补传后同步成功' : '已同步到执行侧') :
        delivery?.sync_retry && arm.status === 'uploading' ? '正在补传' :
        delivery?.guarded_submit ? (receipt ? '平台已接收，未返回同步状态' :
          round.phase === 'rejected' ? '平台已拒绝' : round.phase === 'confirm' ? '正在核对提交结果' :
          round.phase === 'queued' ? '等待平台核对程序' : '未返回同步状态') : '';
      evalRow(table.body, [link, element('small', [evalStatus(arm.status), receipt, sync].filter(Boolean).join(' · '))], [
        cell?.passed && cell.execution_failed ? [verdict(cell, arm), element('small', evalExitNote(cell))] : verdict(cell, arm), tokens(cell),
        timing(cell), measured(count(cell?.tool_calls), cell?.tool_calls_source),
        cell?.usd == null ? '—' : decimals(cell.usd, 4),
      ]);
    }
    const note = failed && !primary.pairs ? '平台计时范围比程序更广。程序和模型 API 耗时取自做题日志。' : overlap == null ? '缺少两组完整的作答起止时间，暂时无法判断是否并行。'
      : `从最早开始到最后结束共 ${seconds(span)}，两组作答时间重叠 ${seconds(overlap)}。`;
    const section = evalSection('单题对比 · ' + plan.tasks[0], note, table.wrap);
    const rates = [['平台', platformRatio], ['日志含缓存', traceRatio], ['日志不含缓存', uncachedRatio]]
      .filter(([, value]) => value != null).map(([label, value]) => label + ' ' + ratio(value));
    if (rates.length > 1) {
      section.append(element('p', 'Token 用量比（ASES ÷ OpenCode）　' + rates.join('　') +
        '。日志不含缓存时只计算普通输入和输出。各口径不能相加。', 'note'));
    }
    section.append(element('p', primary.reason + ' 点击方案名查看日志。缺失的用量显示为「—」。', 'note'));
    const usage = element('details');
    usage.dataset.key = 'paired-usage';
    usage.append(element('summary', '查看输入、输出和各角色的模型调用次数'));
    const breakdown = evalTable(['方案', '输入（含缓存）', '输出', '单次最多 Token', 'OpenCode', '主控', '专家', '会商'], 'experiment-pairs');
    const openings = [];
    for (const arm of job.arms) {
      const data = arms[arm.index]?.usage;
      evalRow(breakdown.body, name(arm.index), [count(data?.input), count(data?.output), count(data?.peak),
        ...['opencode', 'main', 'expert', 'consult'].map(role => count(data?.calls?.[role]))]);
      const start = data?.opening;
      if (start) {
        const evidence = start.evidence == null ? '' : `，其中 ${count(start.evidence)} 个区域提供了原文线索`;
        openings.push(element('p', `${name(arm.index)} 开局收到 ${count(start.replies)} / ${count(start.regions)} 个区域的有效回复${evidence}。` +
          `本地网关并发峰值 ${count(start.peak)}，用时 ${count(start.ms)} 毫秒，消耗 ${count(start.tokens)} Token，已计入总量。`, 'note'));
      }
    }
    usage.append(breakdown.wrap, ...openings, element('p', '明细取自执行日志，可能与平台的缓存计量方式不同。一个专家可以多次调用模型。API 耗时是每次请求耗时之和，并行时可能超过程序耗时。', 'note'));
    section.append(usage);
    if (!plan.baseline_verified || primary.pairs && primary.window_checked < 2) {
      section.append(element('p', '尚未核实模型的 1M 容量或两组实际执行窗口。', 'experiment-warning'));
    }
    if (failed && !primary.pairs) return [section, diagnoses()];
    const details = element('details');
    details.dataset.key = 'paired-statistics';
    details.append(element('summary', '查看配对统计和实验目标'), comparisons(), goals());
    return [section, diagnoses(), details];
  }
  const patch = {nonempty: '有改动', empty: '无改动', listed: '未标大小', missing: '缺失', ambiguous: '多份记录'};
  evalTiles(check ? [
    ['提交程序', check.submitted ? '已接收' : unknown, check.simulated ? '模拟数据' : '1 题 · 1 组 · 1 轮'],
    ['执行记录', check.timed_out ? '已超时' : check.agent_ok ? '已核实' : check.trace ? '待核实' : unknown,
      check.trace ? '已收到日志' : 'OpenCode 探查与 ASES 主控'],
    ['代码补丁', patch[original?.patch ?? check.patch] ?? unknown, '本次作答提交的改动'],
    ['平台判题', original?.platform_passed != null ? (original.platform_passed ? '通过' : '未通过') :
      check.graded ? check.passed ? '通过' : '未通过' : unknown,
      check.runner_fault ? '不计入 ASES 成绩' : reviewed ? '反馈已生成' : pending ? '等待分析' : '分析未完成'],
  ] : [
    ['已结束的运行', `${finished} / ${job.progress?.total ?? job.arms.length * plan.repeats.length}`, primary.simulated ? '模拟数据' : plan.formal ? '正式验收' : '探索实验'],
    ...(single ? [
      ['同题同轮配对', `${primary.pairs} / ${primary.expected_pairs}`, `覆盖 ${primary.tasks} / ${primary.expected_tasks} 题`],
      [name(primary.left), rate(primary.left_rate), '共同作答题目的通过率'],
      [name(primary.right), rate(primary.right_rate), '共同作答题目的通过率'],
    ] : [
      ['配对完整的比较', `${results.comparisons.filter(row => row.pairs === row.expected_pairs).length} / ${results.comparisons.length}`, '按题目与轮次核对'],
      ['本轮评测', `${plan.attempts} 次`, `${plan.tasks.length} 题 × ${plan.arms.length} 组`],
      ['每次调用的窗口', tokenSize(plan.requested_window), '所有组使用同一上限'],
    ]),
  ]);

  function quickReport() {
    const verified = check.loop_verified;
    const title = check.simulated ? '模拟联调' : verified ? '评测流程已跑通' :
      pending ? '正在检查评测流程' : check.verified ? '执行已核实，分析未完成' : '评测流程未核实';
    const notes = ['这里检查程序是否按计划运行。题目答得对不对，请看「平台判题」。'];
    if (check.simulated) notes.push('模拟结果仅用于验证门户，无法证明内网执行成功。');
    if (verified) notes.push('已核实 200K 执行记录、非空补丁、判题和' + (wantsModel ? ' InferHub 分析。' : '本地规则分析。'));
    if (check.timed_out) notes.push('已达到作答时限，请查看最后一条工具或模型记录。');
    if (!pending && !verified && !check.simulated) {
      if (!check.submitted) notes.push('平台未返回运行编号，请查看提交记录。');
      else if (!check.trace) notes.push('没有取得可解析的做题日志。可点「补取执行记录」，无需重新跑题。');
      else if (check.window_issues?.length) notes.push('执行记录缺少或不符合计划的字段有 ' + check.window_issues.join('、') + '。');
      else if (!check.agent_ok && !check.timed_out) notes.push('请核对退出码、结束事件和作答时限。');
      if (check.patch !== 'nonempty') notes.push('未核实非空补丁，请查看本次代码改动。');
      if (!check.graded) notes.push('缺少判题结果，零改动可能导致平台跳过判题。');
      if (wantsModel && !check.analysis_ok) notes.push('尚未核实 InferHub 分析。确认本机代理可用后可点「重新分析」。');
    }
    if (pending) notes.push('目标 10 分钟内完成，排队和判题时间取决于平台。');
    const section = evalSection(title, notes.join(''));
    section.id = 'experiment-check';
    return section;
  }

  function attemptLink(index, task, rep, attempt, title, outcome) {
    const arm = job.arms[index];
    if (!attempt) return button(title, () => choose('eval', arm.id, true), 'link-button');
    const link = button(title, () => {
      const round = arm.rounds.find(r => r.task === task && r.repeat_index === rep) ?? {rep};
      detail.open({...arm, spec: {eval_set: name(index)}}, round, {id: attempt, short_id: task, ...outcome});
    }, 'link-button');
    link.setAttribute('aria-label', `查看${name(index)}的做题过程，${task}，第 ${rep} 轮`);
    return link;
  }

  function discordantPairs(item) {
    const pairs = item.paired.filter(pair => pair.left.passed !== pair.right.passed);
    if (!pairs.length) return element('span', '—', 'note');
    const box = element('details', undefined, 'experiment-cases');
    box.dataset.key = `pairs-${item.key}`;
    box.append(element('summary', `查看 ${pairs.length} 对`));
    box.addEventListener('toggle', () => {
      if (!box.open || box.children.length > 1) return;
      for (const {task, rep, left, right} of pairs) {
        const line = element('div');
        line.append(element('span', `${task} · 第 ${rep} 轮`));
        for (const [index, row] of [[item.left, left], [item.right, right]]) {
          const text = `${name(index)} ${row.passed ? '通过' : '失败'}`;
          line.append(attemptLink(index, task, rep, row.attempt, text, {resolved: row.passed, status: row.status}));
        }
        box.append(line);
      }
    });
    return box;
  }

  function processCounts(item) {
    const counts = element('details', undefined, 'experiment-counts');
    counts.dataset.key = `counts-${item.key}`;
    for (const [index, side] of [[item.left, item.left_diagnostics], [item.right, item.right_diagnostics]]) {
      const shares = sourceNotes(side?.source_metrics);
      for (const [label, entry] of [['作答前保留的助手结论', side?.handoff], ['已核实或驳回的黑板条目', side?.evidence]]) {
        if (entry?.rate != null) shares.push(`${label} ${entry.numerator}/${entry.denominator}`);
      }
      if (shares.length) counts.append(element('small', [name(index), ...shares].join(' · ')));
    }
    if (counts.children.length) {
      counts.prepend(element('summary', '导航、取回与交接核验记录'));
      return counts;
    }
    return null;
  }

  function comparisons() {
    const knockout = plan.key === 'ablation-knockout';
    const section = evalSection(north ? 'ASES 和大窗口 OpenCode 的通过率差' :
      knockout ? '关闭能力后的变化' : '逐项开启能力后的变化', '');
    const labels = {
      pending: ['run', '等待配对'], pilot: ['idle', '试跑'], incomplete: ['warn', '数据不全'],
      unverified: ['warn', '配置待核验'], unclear: ['idle', '证据不足'], inferior: ['bad', '低于合格线'],
      non_inferior: ['good', '通过率差达到合格线'], superior: ['good', '优于对照'], over_budget: ['bad', '超过用量上限'],
      exploratory: ['idle', '探索性对比'],
      cost_unknown: ['warn', '待核实费用'], simulated: ['warn', '模拟数据'],
    };
    if (single && job.suite_note) {
      section.append(element('p', job.suite_note, 'experiment-warning'));
    } else if (single) {
      const summary = element('div', undefined, 'experiment-effect');
      const delta = element('div');
      delta.append(element('strong', points(primary.delta)), element('span', ' 个百分点'));
      const note = element('div');
      note.append(evalPill(...(labels[primary.verdict] ?? ['idle', primary.verdict])),
        element('span', `95% 区间 ${interval(primary)}`));
      summary.append(delta, note);
      const direction = `${name(primary.left)} − ${name(primary.right)}`;
      section.append(summary, element('p', `${direction}。 ${primary.reason}`));
    } else if (knockout) {
      section.append(element('p', '用八项全开组的通过率减去各组的通过率。一起关闭多项能力时，差值只能说明它们的共同影响。'));
    } else {
      section.append(element('p', '从基础工具开始，按顺序每次增加一项能力。每个差值只反映该步骤在前置能力已开启时带来的变化。'));
    }
    const capacity = plan.capacity ? `网关公布的模型上限为 ${tokenSize(plan.capacity)}`
      : plan.baseline_verified ? `启动时手动确认模型至少支持 ${tokenSize(plan.requested_window)}` : '模型窗口上限待确认';
    section.append(element('p', [plan.opencode_version && `OpenCode ${plan.opencode_version}`, capacity].filter(Boolean).join(' · '), 'note'));
    const headings = ['比较方向', '配对 / 计划', '差值与 95% 区间', '胜 / 负 / 平（题）'];
    if (!plan.formal) headings.push('结果不同的轮次');
    const table = evalTable(headings, 'experiment-pairs');
    const scale = Math.max(.03, ...results.comparisons.flatMap(row => (row.ci ?? [row.delta]).map(Math.abs)));
    const position = value => `${50 * (1 + value / scale)}%`;
    for (const item of results.comparisons) {
      const heading = [element('strong', item.name), element('small', `${name(item.left)} − ${name(item.right)}`),
        element('small', `${rate(item.left_rate)} − ${rate(item.right_rate)}`)];
      const counts = processCounts(item);
      if (counts) heading.push(counts);
      if ((!single || item !== primary) && (item.verdict !== 'exploratory' || item.activated_pairs === 0 && item.traced_pairs > 0)) {
        heading.push(element('small', item.reason, 'experiment-warning'));
      }
      const coverage = [`${item.pairs} / ${item.expected_pairs}`, element('small', `窗口核验 ${item.window_checked} / ${item.window_expected}`)];
      if (item.ability && item.traced_pairs) {
        coverage.push(element('small', `记录到调用 ${item.activated_pairs} / ${item.traced_pairs}`));
      }
      if (item.cost_ratio != null) {
        coverage.push(element('small', `${item.cost_basis === 'usd' ? '费用' : 'Token'} ${decimals(item.cost_ratio, 2)}× · ${item.cost_tasks} 题`));
      }
      if (item.time_ratio != null) coverage.push(element('small', `耗时 ${decimals(item.time_ratio, 2)}× · ${item.time_tasks} 题`));
      const delta = [element('strong', points(item.delta)), element('small', interval(item))];
      if (item.delta != null) {
        const track = element('span', undefined, 'experiment-interval');
        track.setAttribute('aria-hidden', 'true');
        track.style.setProperty('--estimate', position(item.delta));
        if (item.ci) {
          const line = element('span');
          line.style.left = position(item.ci[0]);
          line.style.width = `${50 * (item.ci[1] - item.ci[0]) / scale}%`;
          track.append(line);
        }
        delta.push(track);
      }
      const cells = [coverage, delta, `${item.wins} / ${item.losses} / ${item.ties}`];
      if (!plan.formal) cells.push(discordantPairs(item));
      evalRow(table.body, heading, cells);
    }
    section.append(table.wrap, element('p', '每题只比较同轮结果，再对各题的通过率差取平均。95% 区间越宽，差距越难确定。蓝点在零线右侧时，前一方案通过率更高。窗口核验统计双方的答题记录。', 'note'));
    if (!single) section.append(element('p', '一次比较多项能力时，偶然出现差异的机会更大。建议单独复测有差异的能力。', 'note'));
    return section;
  }

  function goals() {
    const table = evalTable(['关键指标', '本轮测量', '合格线'], 'experiment-goals');
    for (const metric of results.metrics) {
      const source = snapshot.content.design.metrics.find(row => row.title === metric.title);
      const title = element('span', metric.title);
      if (source) {
        title.dataset.value = source.how;
        title.dataset.label = `远期目标 · ${source.goal}`;
        title.tabIndex = 0;
        title.className = 'arm-ability';
      }
      const value = element('strong', metric.value ?? '待测');
      const measurement = metric.reason ? [value, element('small', metric.reason)] : value;
      evalRow(table.body, title, [measurement, source?.pass ?? '—']);
    }
    return evalSection('目标与本轮结果', '', table.wrap);
  }

  function diagnoses() {
    const section = evalSection('执行诊断与优化建议', '');
    section.classList.add('experiment-diagnosis');
    section.id = 'experiment-diagnosis';
    section.setAttribute('data-job-id', job.id);
    section.setAttribute('data-analysis-status', diagnosis?.status || 'waiting');
    section.setAttribute('data-analysis-source', diagnosis?.source === 'inferhub' ? 'inferhub' :
      diagnosis?.model_error ? 'fallback' : diagnosis?.source === 'rules' ? 'rules' : 'pending');
    if (diagnosis?.status === 'skipped') {
      section.append(element('p', '实验已停止，跳过自动分析。', 'note'));
      return section;
    }
    if (!diagnosis || diagnosis.status === 'waiting' || diagnosis.status === 'running') {
      const message = !job.finished_at ? '各组评测结束后在本机后台分析，关闭此页不影响生成报告。' :
        diagnosis?.status === 'running' ? '评测已结束，后台正在核对判题、请求和工具记录，生成性能报告…' :
          '评测已结束，后台正等待平台补齐做题记录。可稍后从任务历史查看报告。';
      const model = diagnosis?.requested_model ?? plan.analysis_model;
      section.append(element('p', message + (job.finished_at && wantsModel ? ' 分析模型 · ' + (model || '自动选择') : ''), 'note'));
      return section;
    }
    const save = button('下载反馈摘要', () => downloadExperimentFeedback(job));
    save.id = 'experiment-feedback';
    const actions = element('div', undefined, 'experiment-source');
    const source = diagnosis.source === 'inferhub' ? `分析模型 · InferHub · ${diagnosis.model}` : '本地规则';
    actions.append(element('span', diagnosis.status === 'failed' ? '分析未完成' : source));
    const legacyFailure = diagnosis.source === 'rules' && diagnosis.note?.includes('InferHub') &&
      diagnosis.note.includes('已采用本机规则');
    const modelFailure = diagnosis.model_error || legacyFailure;
    const noEvidence = wantsModel && diagnosis.status === 'ready' && diagnosis.source === 'rules' &&
      !modelFailure && !diagnosis.evidence?.length;
    const showAlert = diagnosis.status === 'failed' || modelFailure || noEvidence;
    if (showAlert) {
      const model = diagnosis.attempted_model || (diagnosis.requested_model ?? plan.analysis_model) || '自动选择';
      const alert = element('div', undefined, 'analysis-failure');
      alert.setAttribute('role', 'alert');
      const title = modelFailure ? '模型分析失败 · ' + model : noEvidence ? '未调用分析模型' : '分析失败';
      alert.append(element('strong', title),
        element('p', diagnosis.model_error || diagnosis.note || '请稍后重试。'));
      if (diagnosis.model_error) alert.append(element('p', '以下为本机规则结果。可更换分析模型后重试。'));
      section.append(alert);
    }
    const picker = job.finished_at && !plan.formal ? analysisPicker(job, request, reload) : null;
    if (picker) actions.append(picker.toggle);
    actions.append(save);
    section.append(actions);
    if (job.finished_at && job.can_download_logs && !plan.formal) {
      const local = element('a', '下载 DSH 本地分析包', 'button-link');
      local.id = 'experiment-download-dsh';
      local.href = `/api/eval/jobs/${job.id}/logs.zip`;
      local.download = `ases-logs-${job.id}.zip`;
      actions.prepend(local);
      const note = job.can_sync ? '点击后读取两组可用的原始记录。' : '当前仅导出本机快照，请检查缺失记录。';
      section.append(element('p', note + '包内含分析提示词和回传模板。原始材料可能含代码或凭据，仅供 DSH 在本机读取，只回传脱敏结论。', 'note'));
    }
    if (picker) section.append(picker.panel);
    if (diagnosis.status === 'ready' && diagnosis.performance?.panels?.length && job.can_download_logs) {
      const view = element('a', '查看性能报告', 'button-link');
      view.href = `/api/eval/jobs/${job.id}/analysis.html`;
      view.target = '_blank';
      view.rel = 'noopener';
      const download = element('a', '下载离线报告', 'button-link');
      download.href = view.href + '?download=1';
      download.download = `ases-analysis-${job.id}.html`;
      actions.prepend(view, download);
      const report = job.optimization_report;
      if (report?.text && report.id && !plan.formal && job.finished_at) {
        section.setAttribute('data-report-id', report.id);
        const preview = element('details', undefined, 'optimization-preview');
        const body = element('textarea', report.text);
        body.id = 'experiment-optimization-text';
        body.readOnly = true;
        body.spellcheck = false;
        body.setAttribute('aria-label', '脱敏优化报告正文');
        const feedback = element('p', '报告包含匿名指标、模型选中的检查点、ASES 文件与函数名和复测方案。模型原文、题面、源码、补丁和日志留在本机。', 'note');
        feedback.setAttribute('role', 'status');
        const copy = button('复制脱敏优化报告', async () => {
          copy.disabled = true;
          copy.setAttribute('data-copy-status', 'copying');
          try {
            await navigator.clipboard.writeText(report.text);
            copy.setAttribute('data-copy-status', 'copied');
            feedback.textContent = '已复制完整优化报告，可以粘贴到指定会话。';
          } catch {
            copy.setAttribute('data-copy-status', 'manual');
            preview.open = true;
            body.focus();
            body.select();
            feedback.textContent = '浏览器未允许自动复制。请复制下方已选中的报告正文。';
          } finally {
            copy.disabled = false;
          }
        });
        copy.id = 'experiment-copy-optimization';
        copy.setAttribute('data-copy-status', 'idle');
        copy.setAttribute('aria-controls', body.id);
        actions.prepend(copy);
        preview.append(element('summary', '查看将复制的内容 · ' + number.format(report.text.length) + ' 字符'), body);
        section.append(feedback, preview);
      }
      const iteration = diagnosis.performance.iteration;
      if (iteration) {
        const handoff = element('a', '下载优化迭代单', 'button-link');
        handoff.href = `/api/eval/jobs/${job.id}/iteration.md`;
        handoff.download = `ases-iteration-${job.id}.md`;
        download.after(handoff);
        const next = iteration.proposals[0];
        if (next) {
          section.append(element('p', `优先复核 · ${next.action.axis} · ${next.action.title}（${next.count} 题）`));
          section.append(element('p', next.action.change));
        }
        section.append(element('p', iteration.scope + '迭代单可交给仓库 Agent 核查，不会自动改代码或重新评测。', 'note'));
      }
      const panel = diagnosis.performance.panels[0];
      if (panel.notes.length) section.append(element('p', panel.notes[0]));
      for (const row of panel.rows || []) {
        if (!row.progress?.length) continue;
        const details = element('details');
        details.append(element('summary', `${row.name} · 主控动作、截断前后用量与测试记录`));
        for (const fact of row.progress) details.append(element('p', fact));
        section.append(details);
      }
      if (panel.actions.length) {
        const top = panel.actions[0];
        section.append(element('p', `${panel.task} · ${top.priority} · ${top.tech}　${top.observed}`));
      }
    }
    section.append(element('p', '反馈摘要以 T1、T2 代替题号，模型记为 myai/M。分享前请按公司规定复核分析文字。', 'note'));
    if (diagnosis.summary) section.append(element('p', diagnosis.summary));
    if (diagnosis.note && !showAlert) section.append(element('p', diagnosis.note, 'note'));
    const cases = new Map((diagnosis.evidence ?? []).map(row => [row.id, row]));
    if (plan.key === 'smoke' && job.finished_at) {
      section.append(element('p', job.can_sync
        ? '重新分析会核对两组做题日志、判题分组和可用的模型实录，不会提交任务或重新判题。'
        : '当前未连接原评测平台，重新分析只能使用本机已存的摘要。', 'note'));
    }
    const findings = diagnosis.findings ?? [];
    for (const finding of findings) {
      const block = element('article', undefined, 'experiment-finding');
      const affected = new Set(finding.evidence_ids.map(id => cases.get(id)).filter(Boolean).map(row => name(row.arm)));
      const who = plan.key === 'smoke' && affected.size ? [...affected].join('、') + ' · ' : '';
      block.append(element('strong', who + finding.title));
      for (const id of finding.evidence_ids) {
        const row = cases.get(id);
        if (!row?.recording_checks?.length) continue;
        const evidence = element('p');
        evidence.append(element('span', affected.size > 1 ? name(row.arm) : '复查结果'), row.recording_checks.join(''));
        block.append(evidence);
      }
      const labels = finding.confirmed ? ['已确认', '修复与验证'] : ['可能的原因', '验证建议'];
      for (const [label, text] of [[labels[0], finding.hypothesis], ['反证与缺口', finding.countercheck], [labels[1], finding.suggestion]]) {
        if (!text) continue;
        const paragraph = element('p');
        paragraph.append(element('span', label), text);
        block.append(paragraph);
      }
      for (const id of finding.evidence_ids) {
        const row = cases.get(id);
        if (!row) continue;
        const link = button(`${id} · ${row.task}`, () => {
          const proof = section.querySelector(`[data-key="evidence-${CSS.escape(id)}"]`);
          proof.open = true;
          proof.querySelector('summary').focus();
        }, 'link-button');
        block.append(link);
      }
      section.append(block);
    }
    if (cases.size) {
      const input = element('details', undefined, 'experiment-evidence');
      input.dataset.key = 'analysis-input';
      input.append(element('summary', '查看分析输入和数据范围'));
      const method = diagnosis.source === 'inferhub' ? 'InferHub 已返回分析。' + (diagnosis.route ?? '')
        : wantsModel ? '本次使用本地规则，未取得有效的模型分析。' : '本次只使用本地规则。';
      input.append(element('p', method));
      if (diagnosis.analysis_prompt) {
        const prompt = element('details');
        prompt.id = 'experiment-analysis-prompt';
        prompt.append(element('summary', '查看本次分析提示词'), element('pre', diagnosis.analysis_prompt));
        input.append(prompt);
      }
      input.append(element('p', '启用模型分析时，仅将下列证据编号和事实作为任务数据提供给模型。不发送题面、题号、平台编号、请求原文、完整日志、代码或补丁内容。'));
      const observations = Object.fromEntries([...cases.values()].map(row => [row.id, row.facts]));
      input.append(element('pre', JSON.stringify(observations, null, 2)));
      section.append(input);
    }
    for (const row of cases.values()) {
      const box = element('details', undefined, 'experiment-evidence');
      box.dataset.key = `evidence-${row.id}`;
      const alias = 'T' + (job.tasks.findIndex(item => item.task === row.task) + 1);
      box.append(element('summary', `${row.id} · ${alias} · ${row.task} · ${name(row.arm)} · 第 ${row.rep} 轮`));
      for (const fact of row.facts) box.append(element('p', fact));
      const label = row.no_trace ? '查看全部文件' : '查看做题日志';
      const title = row.attempt_id ? `${label} · ${row.attempt_id}` : '查看方案详情';
      box.append(attemptLink(row.arm, row.task, row.rep, row.attempt_id, title,
        {status: row.status, resolved: row.passed, execution_failed: row.execution_failed, no_trace: row.no_trace,
          agent_exit: primary?.single_task?.arms[row.arm]?.agent_exit, step_limit: primary?.single_task?.arms[row.arm]?.step_limit}));
      section.append(box);
    }
    return section;
  }

  function runs() {
    const table = evalTable(['方案', '已通过 / 已判', '状态', '每题 token', '每题耗时'], 'eval-plans');
    for (const arm of job.arms) {
      const {stats} = arm;
      const label = plan.formal ? element('strong', name(arm.index))
        : button(name(arm.index), () => choose('eval', arm.id, true), 'link-button');
      const heading = [label];
      const count = [element('strong', `${stats.passed} / ${stats.graded}`), element('small', rate(stats.pass_rate))];
      const status = [arm.rounds.some(row => row.runner_fault) ? evalPill('bad', '平台未能获取程序包') :
        evalPill(evalTone(arm.status), evalStatus(arm.status))];
      if (stats.broken) status.push(element('small', `${stats.broken} 次运行出错或停止`));
      evalRow(table.body, heading, [count, status, evalCount(stats.tokens_per_run), evalDuration(stats.seconds_per_run)]);
    }
    return evalSection('各组运行记录', plan.formal ? '独立验收仅报告结果，问题分析使用开发集。'
      : '各组按实际返回的题目汇总。点击方案名查看该组全部日志。', table.wrap);
  }

  if (check?.runner_fault) return [runs()];
  const sections = [check ? quickReport() : comparisons()];
  if (!plan.formal) sections.push(diagnoses());
  if (!check) sections.push(goals());
  sections.push(runs());
  return sections;
}
