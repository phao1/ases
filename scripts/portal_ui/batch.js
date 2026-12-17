function mountBatchForm(request, choose) {
  const form = byId('batch-form');
  const fields = form.elements;
  const groups = [...form.querySelectorAll('input[name="groups"]')];
  const start = byId('batch-start');
  const checkModel = byId('batch-model-test');
  const modelResult = byId('batch-model-result');
  const price = form.querySelector('[data-batch-price]');
  const techniques = byId('batch-techniques');
  let options;
  let starting = false;
  let testing = false;
  let kernelLocal = true;

  const currentSuite = () => options?.suites.find(suite => suite.id === fields.suite?.value);
  const modelSource = () => options?.model_configs.find(source => source.id === fields.model_config.value);
  const currentModel = () => modelSource()?.model_profiles.find(model => model.name === fields.model_profile.value);
  const selection = () => fields.amount.value === 'all' ? {mode: 'all'} : {mode: 'first', limit: +fields.amount.value};
  const chosenGroups = () => groups.filter(input => input.checked && (input.value === 'C' || !input.disabled))
    .map(input => input.value);
  const techniqueValues = () => Object.fromEntries([...techniques.querySelectorAll('select')]
    .map(select => [select.name, select.value]));
  const windowValues = () => fields.window_preset.value === 'custom'
    ? [fields.small_window.valueAsNumber, fields.big_window.valueAsNumber]
    : fields.window_preset.value.split(',').map(Number);

  function setWindows(preferred = windowValues(), usePreset = false) {
    const model = currentModel();
    if (!model) return;
    const limit = model.window;
    for (const item of fields.window_preset.options) {
      if (item.value === 'custom') continue;
      item.disabled = Number(item.value.split(',')[1]) > limit;
      const [small, big] = item.value.split(',').map(Number);
      item.textContent = `${tokenSize(small)} 对 ${tokenSize(big)}${item.disabled ? '（超过模型窗口）' : ''}`;
    }
    const presets = [...fields.window_preset.options].filter(item => !item.disabled && item.value !== 'custom');
    const matching = presets.find(item => item.value === preferred.join(','));
    const preset = matching ?? (usePreset && preferred[1] > limit ? presets[0] : undefined);
    fields.window_preset.value = preset?.value ?? 'custom';
    const [small, big] = preset ? preset.value.split(',').map(Number) : preferred;
    const bigWindow = Math.min(big || limit, limit);
    const smallWindow = usePreset && small >= bigWindow && big > limit ? Math.max(1, Math.floor(bigWindow / 2)) : small;
    fields.big_window.value = bigWindow;
    fields.small_window.value = Math.min(smallWindow || bigWindow, bigWindow);
    fields.small_window.max = fields.big_window.max = limit;
  }

  function update() {
    const suite = currentSuite();
    const model = currentModel();
    const counts = suite?.counts[fields.amount.value] ?? {};
    const tasks = counts.C ?? 0;
    for (const input of groups) {
      const count = counts[input.value] ?? 0;
      const hint = byId(`batch-hint-${input.value}`);
      input.disabled = input.value === 'C' || !count;
      if (input.disabled && input.value !== 'C') input.checked = false;
      hint.textContent = !tasks ? '' : input.value === 'C' ? '默认参加全部题目'
        : !count ? '只做问答，所选题目里没有问答题' : count < tasks ? `只参与其中 ${count} 道问答题` : '';
    }
    const kernel = options?.kernels.find(value => value.name === fields.kernel.value);
    kernelLocal = kernel?.name !== 'pi-docker' && kernel?.resolved !== 'pi-docker';
    fields.isolation.disabled = !kernelLocal;
    const free = model?.free === true;
    price.hidden = !model || free;
    fields.budget_usd.disabled = fields.confirm_cost.disabled = price.hidden;
    byId('batch-time').hidden = !free;
    const custom = fields.window_preset.value === 'custom';
    for (const label of form.querySelectorAll('[data-batch-custom]')) {
      label.hidden = !custom;
      label.querySelector('input').disabled = !custom;
    }
    byId('batch-window-hint').textContent = model ? `前一个数是小窗口，后一个是大窗口。模型每次最多处理 ${tokenSize(model.window)} token。` : '';
    const [small, big] = windowValues();
    const validWindows = model && small > 0 && small <= big && big <= model.window;
    if (model && !validWindows) byId('batch-window-hint').textContent += ' 请让小窗口不超过大窗口。';
    const reps = fields.reps.valueAsNumber;
    const selected = chosenGroups();
    const attempts = selected.reduce((total, group) => total + (counts[group] ?? 0), 0) * reps;
    const calls = selected.reduce((total, group) =>
      total + (counts[group] ?? 0) * (suite?.estimated_calls[group] ?? 0), 0) * reps;
    const parts = [`${tasks} 题`, `${selected.length} 组`];
    if (reps > 1) parts.push(`${reps} 遍`);
    const total = attempts === tasks * selected.length * reps
      ? `${parts.join(' × ')} = ${number.format(attempts)} 次`
      : `${parts.join('、')}，实际运行 ${number.format(attempts)} 次`;
    byId('batch-summary').textContent = tasks && reps > 0
      ? `将运行 ${total}，预计约 ${number.format(calls)} 次模型调用${free ? '，' + noPriceLabel(model) : ''}`
      : '请选择一套可运行的评测集。';
    start.disabled = starting || !tasks || !model || !kernel?.available || !validWindows ||
      !form.checkValidity() || (!free && !fields.confirm_cost.checked);
    checkModel.disabled = testing || !model;
  }

  function selectSuite(resetGroups) {
    const suite = currentSuite();
    if (suite && resetGroups) {
      for (const input of groups) input.checked = suite.default_groups.includes(input.value);
      setWindows(suite.default_windows, true);
    }
    update();
  }

  function configure(newOptions, selection) {
    const previousSuite = currentSuite()?.id;
    const previousModel = selection?.model_profile ?? fields.model_profile.value;
    const previousConfig = selection?.model_config ?? fields.model_config.value;
    const previousKernel = fields.kernel.value;
    const previousTechniques = techniqueValues();
    const first = !options;
    options = newOptions;
    byId('batch-suites').replaceChildren(...options.suites.map((suite, i) => {
      const label = element('label', undefined, 'batch-suite');
      const input = element('input');
      input.type = 'radio';
      input.name = 'suite';
      input.value = suite.id;
      input.disabled = !suite.available;
      input.checked = suite.available && suite.id === (previousSuite ?? options.defaults.suite);
      const summary = element('span');
      const name = glossary.suites[suite.id]?.name ?? suite.title;
      summary.append(element('strong', name), element('span', suite.description),
                     element('small', `${number.format(suite.task_count)} 题`));
      if (suite.reason) {
        const hint = element('small', suite.reason, 'batch-suite-reason');
        hint.id = `batch-suite-reason-${i}`;
        input.setAttribute('aria-describedby', hint.id);
        summary.append(hint);
      }
      label.append(input, summary);
      return label;
    }));
    if (!currentSuite()?.available) {
      const fallback = byId('batch-suites').querySelector('input:not(:disabled)');
      if (fallback) fallback.checked = true;
    }

    configureModelSources(fields.model_config, options.model_configs, previousConfig);
    const source = modelSource();
    configureModel(fields.model_profile, source.model_profiles, source.default_profile, previousModel);
    if (selection) modelResult.hidden = true;
    configureKernel(fields.kernel, byId('batch-kernel-hints'), options, previousKernel);
    techniques.replaceChildren(...options.techniques.map(technique => {
      const field = element('div', undefined, 'batch-technique');
      const label = element('label', technique.name);
      const select = element('select');
      select.name = technique.id;
      select.id = label.htmlFor = `batch-technique-${technique.id}`;
      const help = element('small', technique.explain);
      help.id = `${select.id}-help`;
      select.setAttribute('aria-describedby', help.id);
      const previous = previousTechniques[technique.id];
      const choices = technique.options;
      selectOptions(select, Object.entries(choices), Object.hasOwn(choices, previous) ? previous : undefined);
      field.append(label, select, help);
      return field;
    }));
    if (first) {
      fields.concurrency.value = options.defaults.concurrency;
      fields.reps.value = options.defaults.reps;
      fields.isolation.value = options.defaults.isolation;
      fields.budget_usd.value = options.defaults.budget_usd;
    }
    fields.budget_usd.max = options.max_usd;
    if (fields.budget_usd.valueAsNumber > options.max_usd) {
      fields.budget_usd.value = options.max_usd;
      fields.confirm_cost.checked = false;
    }
    const {cpus, memory_bytes: bytes} = options.hints;
    const memory = bytes ? `，内存约 ${decimals(bytes / 1024 ** 3, 1)} GB` : '';
    byId('batch-machine').textContent = `本机有 ${cpus} 个可用处理器核心${memory}，可以先同时跑 ${options.defaults.concurrency} 次。`;
    selectSuite(first || currentSuite()?.id !== previousSuite);
    if (!first && currentSuite()?.id === previousSuite) {
      setWindows();
      update();
    }
  }

  form.addEventListener('input', event => {
    const name = event.target.name;
    if (name === 'suite') selectSuite(true);
    if (name === 'model_config') {
      const source = modelSource();
      configureModel(fields.model_profile, source.model_profiles, source.default_profile);
    }
    if (name === 'model_profile' || name === 'model_config') {
      setWindows(currentSuite()?.default_windows, true);
      modelResult.hidden = true;
      fields.confirm_cost.checked = false;
    }
    if (name === 'budget_usd') fields.confirm_cost.checked = false;
    if (name === 'window_preset' && fields.window_preset.value === 'custom' && !fields.big_window.value) setWindows();
    update();
  });
  checkModel.addEventListener('click', async () => {
    const selection = {name: fields.model_profile.value, model_config: fields.model_config.value};
    testing = true;
    update();
    try {
      await showModelTest(request, selection, modelResult, () =>
        fields.model_profile.value === selection.name && fields.model_config.value === selection.model_config);
    } finally {
      testing = false;
      update();
    }
  });
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (start.disabled) return;
    starting = true;
    showLaunchError('batch-error');
    update();
    try {
      const [small_window, big_window] = windowValues();
      const spec = {suite: currentSuite().id, selection: selection(), groups: chosenGroups(),
                    model_config: fields.model_config.value, model_profile: fields.model_profile.value,
                    kernel: fields.kernel.value,
                    isolation: kernelLocal ? fields.isolation.value : 'none', small_window, big_window,
                    concurrency: fields.concurrency.valueAsNumber, reps: fields.reps.valueAsNumber,
                    techniques: techniqueValues()};
      if (!currentModel().free) Object.assign(spec, {budget_usd: fields.budget_usd.valueAsNumber, confirm_cost: true});
      const job = await request('/api/batches', spec);
      fields.confirm_cost.checked = false;
      choose('batch', job.id, true);
    } catch (exc) {
      showSubmitError(form, 'batch-error', exc);
    } finally {
      starting = false;
      update();
    }
  });

  return configure;
}

function batchTable(headers, rows) {
  const table = element('table');
  const head = table.createTHead().insertRow();
  for (const label of headers) {
    const header = element('th', label);
    header.scope = 'col';
    head.append(header);
  }
  const body = table.createTBody();
  for (const [name, ...entries] of rows) {
    const row = body.insertRow();
    const title = element('th', name);
    title.scope = 'row';
    row.append(title);
    for (const entry of entries) {
      const cell = row.insertCell();
      if (typeof entry === 'string') cell.textContent = entry;
      else cell.append(entry);
    }
  }
  return table;
}

function mountBatchView(act) {
  const controls = ['cancel', 'resume', 'retry'];
  for (const name of controls) byId(`batch-${name}`).addEventListener('click', () => act(name));
  let matrixKey, reportKey;
  let reportReady = false;
  const formatDuration = seconds => seconds < 60 ? `${decimals(seconds, 0)} 秒`
    : `${decimals(seconds / 60, 1)} 分钟`;
  const percent = score => score.rate == null ? '—'
    : `${decimals(score.rate * 100)}%（${score.passed}/${score.scored}）`;

  function reset() {
    matrixKey = reportKey = undefined;
    reportReady = false;
    for (const name of ['matrix', 'result-detail', 'report', 'active', 'lanes', 'counters']) byId(`batch-${name}`).replaceChildren();
    for (const name of [...controls, 'report-link', 'export-link']) byId(`batch-${name}`).hidden = true;
    showLaunchError('batch-job-error');
    byId('batch-job-title').textContent = '批量任务';
    byId('batch-job-status').textContent = '正在读取任务';
    byId('batch-job-techniques').hidden = true;
  }

  function draw(job) {
    const groups = Object.keys(job.groups);
    byId('batch-job-title').textContent = glossary.suites[job.spec.suite]?.name ?? job.title;
    byId('batch-job-status').textContent = runStatus[job.status][1];
    const choices = Object.entries(job.spec.techniques).filter(([, value]) => value !== 'auto');
    const techniqueSummary = byId('batch-job-techniques');
    techniqueSummary.textContent = '手动设置 ' + choices.map(([id, value]) => {
      const technique = glossary.switches[id];
      return `${technique.name}（${technique.options[value]}）`;
    }).join(' · ');
    techniqueSummary.hidden = !choices.length;
    byId('batch-cancel').hidden = !['queued', 'running'].includes(job.status);
    byId('batch-resume').hidden = !job.can_resume;
    byId('batch-retry').hidden = !job.can_retry;
    showLaunchError('batch-job-error', job.error || '');
    const {calls, tokens, cost_usd: cost} = job.usage;
    const totals = groups.reduce((acc, group) => [acc[0] + job.groups[group].done, acc[1] + job.groups[group].total], [0, 0]);
    const counters = [`已完成 ${totals[0]}/${totals[1]} 次`, `${number.format(calls)} 次调用`,
                      `${number.format(tokens)} token`, job.free ? noPriceLabel(job) : `已用 ${money(cost)} / $${job.spec.budget_usd}`];
    if (job.eta_s != null) counters.push(`预计还需 ${formatDuration(job.eta_s)}`);
    byId('batch-counters').textContent = counters.join(' · ');
    byId('batch-lanes').replaceChildren(...groups.map(group => {
      const item = job.groups[group];
      const card = element('div', undefined, 'card batch-progress');
      const label = element('label', `${groupName(group)} · ${item.done}/${item.total}`);
      const progress = element('progress');
      progress.max = item.total;
      progress.value = item.done;
      label.append(progress);
      card.append(label, element('p', `通过 ${item.passes} · 未通过 ${item.failures} · 运行故障 ${item.infra_errors}`),
                  element('p', `${number.format(item.calls)} 次调用 · ${number.format(item.tokens)} token`),
                  element('p', `单次最大用量 ${number.format(item.max_tokens)} / ${number.format(item.window)} token`));
      return card;
    }));
    const active = element('ul', undefined, 'launch-hints');
    active.append(...job.running.map(item => element('li',
      `${item.task_id} · ${groupName(item.group)} · 第 ${item.rep + 1} 遍 · 已用 ${formatDuration(item.elapsed_s)}`)));
    byId('batch-active').replaceChildren(job.running.length ? active : quiet('当前没有题目在运行。'));
    const key = `${job.id}/${job.report_version}`;
    if (key !== matrixKey) {
      matrixKey = key;
      drawMatrix(job, groups);
    }
    for (const [name, href] of [['report', job.report_md], ['export', job.export]]) {
      const link = byId(`batch-${name}-link`);
      link.href = href;
      link.hidden = false;
    }
    return `${key}/${job.status}`;
  }

  function drawMatrix(job, groups) {
    const matrix = new Map(job.finished.map(row => [`${row.task_id}/${row.group}/${row.rep}`, row]));
    const rows = job.tasks.flatMap(task => Array.from({length: job.spec.reps}, (_, rep) => [
      job.spec.reps === 1 ? task.id : `${task.id} · 第 ${rep + 1} 遍`, ...groups.map(group => {
        const row = matrix.get(`${task.id}/${group}/${rep}`);
        if (!row) return task.groups.includes(group) ? '等待作答' : '不适用';
        const name = `${task.id} · ${groupName(group)} · 第 ${rep + 1} 遍`;
        const detail = `${name}，${row.reason}`;
        const mark = button(runStatus[row.status][0], () => {
          byId('batch-result-detail').textContent = detail;
        }, `batch-mark ${row.status}`);
        mark.title = row.reason;
        mark.setAttribute('aria-label', detail);
        return mark;
      }),
    ]));
    const node = byId('batch-matrix');
    const focused = node.contains(document.activeElement) ? document.activeElement.getAttribute('aria-label') : null;
    node.replaceChildren(batchTable(['题目', ...groups.map(groupName)], rows));
    if (focused) [...node.querySelectorAll('button')].find(mark => mark.getAttribute('aria-label') === focused)?.focus();
  }

  function drawReport(report, key, partial) {
    reportReady = true;
    reportKey = key;
    const node = byId('batch-report');
    const groups = Object.keys(report.groups);
    const notices = [];
    if (partial) notices.push(element('p', '当前报告随已完成的题目更新。', 'note'));
    if (report.small_sample) notices.push(element('p', '题数太少，不下结论。', 'note'));
    const wrap = (table, label) => {
      const box = element('div', undefined, 'table-wrap batch-tables');
      box.role = 'region';
      box.tabIndex = 0;
      box.setAttribute('aria-label', label);
      box.append(table);
      return box;
    };
    node.replaceChildren(...notices, element('p', '运行服务故障不计入成功率。', 'note'),
      wrap(batchTable(['对照组', '成功率'], groups.map(group => [groupName(group), percent(report.groups[group])])), '各组成功率'));
    if (report.pairs.length) {
      const verdicts = {'insufficient pairs': '题数太少，不下结论', uninformative: '同为零分或满分，无法判断',
        'non-inferior': '在本批题上没有明显落后', inferior: '在本批题上表现较差', inconclusive: '差距尚不确定'};
      const multiple = value => value == null ? '—' : `${decimals(value, 2)} 倍`;
      const signed = value => `${value > 0 ? '+' : ''}${decimals(value * 100)}`;
      const rows = report.pairs.map(pair => [groupName(pair.second), number.format(pair.pairs), signed(pair.delta),
        pair.interval.map(signed).join(' 至 '), pair.sign_p.toFixed(2), multiple(pair.seconds_multiple),
        multiple(pair.tokens_multiple), verdicts[pair.verdict]]);
      node.append(element('h5', 'ASES 与其他做法的同题比较'),
        element('p', '成功率差用 ASES 减去对照组，正数表示 ASES 通过率更高。耗时和用量用 ASES 除以对照组，小于 1 表示用得更少。', 'note'),
        wrap(batchTable(['对照组', '同题数', '成功率差（百分点）', '95% 区间', 'p 值', '耗时', 'token 用量', '判断'], rows), '同题比较'));
      for (const pair of report.pairs) {
        for (const [group, stats] of Object.entries(pair.source_metrics ?? {})) {
          const notes = sourceNotes(stats);
          if (notes.length) node.append(element('p', `与${groupName(pair.second)}配对的题目中，${groupName(group)}的${notes.join('')}`, 'note'));
        }
      }
    }
    node.append(element('h5', '按题型查看'),
      wrap(batchTable(['题型', ...groups.map(groupName)], Object.entries(report.by_type).map(([kind, scores]) =>
        [glossary.task_types[kind].name, ...groups.map(group => percent(scores[group]))])), '各类题目的成功率'));
    if (report.failures.length) {
      node.append(element('h5', '未通过的记录'),
        wrap(batchTable(['题目', '对照组', '第几遍', '原因'], report.failures.map(row =>
          [row.task_id, groupName(row.group), String(row.rep + 1), row.reason])), '未通过的记录'));
    }
    refreshTerms();
  }

  return {reset, draw, drawReport, hasReport: key => reportReady && reportKey === key};
}
