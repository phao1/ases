function showLaunchError(id, text = '') {
  const node = byId(id);
  node.textContent = text;
  node.hidden = !text;
}

function launchErrorText(error) {
  if (/^[\u3400-\u9fff]/.test(error.message)) return error.message;
  if (error.message.includes('maximum')) return '已超过本机门户允许的费用上限。';
  if (/window|context/i.test(error.message)) return '所选窗口超过模型的上限，请调整窗口。';
  if (/repository/i.test(error.message)) return '无法读取代码仓库，请检查地址和访问权限。';
  if (error.status === 404) return '找不到所选任务或报告。';
  if (error.status === 403) return '请在启动服务的这台机器上打开门户。';
  return '请求未能完成。请检查本地服务和所选设置。';
}

function noPriceLabel(model) {
  return model.pricing_unknown ? '未配置单价' : '免费';
}

function configureModel(select, profiles, defaultProfile, previous) {
  const values = profiles.map(model => [model.name, [
    model.label, `${tokenSize(model.window)} token`, model.modalities?.includes('image') && '图像输入',
    model.stream_only && 'SSE', model.free && noPriceLabel(model),
  ].filter(Boolean).join(' · ')]);
  const current = values.some(([name]) => name === previous) ? previous : defaultProfile;
  selectOptions(select, values, current);
}

async function showModelTest(request, selection, output, isCurrent) {
  output.hidden = false;
  output.textContent = '正在检查短回复、工具调用和用量。';
  try {
    const result = await request('/api/models/test', selection);
    if (!isCurrent()) return;
    const list = element('ul', undefined, 'launch-hints');
    list.append(...result.lines.map(line => element('li', line)));
    output.replaceChildren(list);
    refreshTerms();
  } catch (exc) {
    if (isCurrent()) output.textContent = launchErrorText(exc);
  }
}

function configureKernel(select, hints, options, previous) {
  const values = options.kernels.map(kernel => {
    const resolved = kernel.name === 'auto' && options.kernels.find(item => item.name === kernel.resolved)?.label;
    return [kernel.name, [kernel.label, resolved, kernel.version, kernel.available ? null : '不可用']
      .filter(Boolean).join(' · ')];
  });
  const current = options.kernels.some(kernel => kernel.name === previous && kernel.available)
    ? previous : options.defaults.kernel;
  selectOptions(select, values, current);
  const unavailable = options.kernels.filter(kernel => !kernel.available);
  for (const option of select.options) option.disabled = unavailable.some(kernel => kernel.name === option.value);
  hints.replaceChildren(...unavailable.map(kernel => element('li', `${kernel.label} · ${kernel.reason}`)));
  hints.hidden = unavailable.length === 0;
  select.setAttribute('aria-describedby', hints.id);
}

function mountLaunch() {
  byId('launch-placeholder').hidden = true;
  byId('launch-app').hidden = false;
  const form = byId('launch-form');
  const fields = form.elements;
  const confirm = byId('launch-confirm');
  const start = byId('launch-start-button');
  const estimateButton = byId('launch-estimate-button');
  const modelTest = byId('launch-model-test');
  const modelResult = byId('launch-model-result');
  const editor = byId('launch-model-editor');
  const editorStatus = byId('launch-model-editor-status');
  const editorButtons = [...editor.querySelectorAll('button')];
  let discoveredModels = [];
  const cancel = byId('launch-cancel');
  const connection = byId('launch-connection');
  const done = new Set(['completed', 'failed', 'cancelled', 'budget_exhausted', 'interrupted']);
  let selected;
  let options;
  let poll, polling = false, reconnected = false;
  let starting = false, acting = false, testing = false, estimating = false;
  let historyKey, compareKey;

  async function request(path, data) {
    const init = data === undefined ? {} : {
      method: 'POST', headers: {'Content-Type': 'application/json', 'X-ASES-Portal': '1'},
      body: JSON.stringify(data),
    };
    const response = await fetch(path, init);
    const body = await response.json();
    if (!response.ok) {
      const error = new Error(body.error);
      error.status = response.status;
      throw error;
    }
    return body;
  }

  const batchForm = mountBatchForm(request, choose);
  const batchView = mountBatchView(act);
  const modelConfig = () => options?.model_configs.find(item => item.id === fields.model_config.value);
  const model = () => modelConfig()?.model_profiles.find(item => item.name === fields.model_profile.value);
  const kernelAvailable = () => options?.kernels.some(item => item.name === fields.kernel.value && item.available);

  function spec() {
    return {
      repo: fields.repo.value.trim(), ref: fields.ref.value.trim(), mode: fields.mode.value,
      prompt: fields.prompt.value, answer_format: fields.mode.value === 'qa' ? fields.answer_format.value : '',
      groups: [...fields.groups].filter(input => input.checked).map(input => input.value),
      small_window: fields.small_window.valueAsNumber, big_window: fields.big_window.valueAsNumber,
      test_command: fields.test_command.value, model_config: fields.model_config.value,
      model_profile: fields.model_profile.value, kernel: fields.kernel.value,
      ...(model()?.free ? {} : {budget_usd: fields.budget_usd.valueAsNumber}),
    };
  }

  function updateMode() {
    const qa = fields.mode.value === 'qa';
    const b0 = [...fields.groups].find(input => input.value === 'B0');
    b0.disabled = !qa;
    if (!qa) b0.checked = false;
    byId('launch-b0-hint').hidden = qa;
    byId('launch-answer-format').hidden = !qa;
    updateConfirm();
    refreshTerms();
  }

  function updateWindows() {
    for (const label of form.querySelectorAll('[data-launch-window]')) {
      const value = fields[label.dataset.launchWindow + '_window'].valueAsNumber;
      label.textContent = Number.isFinite(value) && value > 0 ? windowPhrase(value) : '请填写窗口上限';
    }
  }

  function updateConfirm() {
    const current = model();
    const free = current?.free === true;
    for (const id of ['launch-price', 'launch-confirm-control']) byId(id).hidden = free;
    fields.budget_usd.disabled = confirm.disabled = free;
    const cap = fields.budget_usd.valueAsNumber;
    byId('launch-confirm-label').textContent = `确认本任务最高支出 $${Number.isFinite(cap) ? cap : '—'}`;
    const hint = byId('launch-free-hint');
    hint.hidden = !free;
    if (free) {
      const calls = [...fields.groups].filter(input => input.checked)
        .reduce((sum, input) => sum + options.compare_calls[input.value], 0);
      hint.textContent = `预计约 ${calls} 次模型调用，${noPriceLabel(current)}。耗时随模型速度和任务而变。`;
    }
    estimateButton.textContent = free ? '估算调用次数' : '估算费用';
    estimateButton.disabled = !current || estimating;
    modelTest.disabled = !current || testing;
    start.disabled = starting || !current || !kernelAvailable() || (!free && (!confirm.checked || !fields.budget_usd.validity.valid));
  }

  function setModelWindows() {
    const current = model();
    if (current) {
      for (const name of ['small_window', 'big_window']) {
        const input = fields[name];
        input.max = current.window;
        if (input.valueAsNumber > current.window) input.value = current.window;
      }
    }
    updateWindows();
  }

  function setConfigProfiles(previous) {
    const source = modelConfig();
    configureModel(fields.model_profile, source.model_profiles, source.default_profile, previous);
    const hint = byId('launch-model-config-hint');
    hint.textContent = source.label === 'models.example.json' ? '示例配置中的接口地址需要替换后才能联调。' : '';
    hint.hidden = !hint.textContent;
  }

  function modelChanged() {
    confirm.checked = false;
    modelResult.hidden = true;
    modelResult.replaceChildren();
    byId('launch-estimate').replaceChildren();
    showLaunchError('launch-error');
    setModelWindows();
    updateConfirm();
  }

  function configure(updated) {
    const first = !options;
    options = updated;
    batchForm(options);
    const selectedConfig = options.model_configs.find(source => source.id === fields.model_config.value && !source.issue);
    selectOptions(fields.model_config, options.model_configs.map(source => [
      source.id, source.issue ? `${source.label}（${source.issue}）` : source.label,
    ]), selectedConfig?.id ?? 'default');
    for (const option of fields.model_config.options) {
      option.disabled = Boolean(options.model_configs.find(source => source.id === option.value).issue);
    }
    setConfigProfiles(selectedConfig ? fields.model_profile.value : undefined);
    configureKernel(fields.kernel, byId('launch-kernel-hints'), options, fields.kernel.value);
    editor.hidden = !options.can_edit_models;
    byId('launch-first-run').hidden = options.model_configs.some(source => source.label !== 'models.example.json'
      && source.model_profiles.some(item => item.name !== 'deepseek-flash'));
    fields.budget_usd.max = options.max_usd;
    if (first || fields.budget_usd.valueAsNumber > options.max_usd) {
      fields.budget_usd.value = options.defaults.budget_usd;
      confirm.checked = false;
    }
    setModelWindows();
    updateConfirm();
    refreshTerms();
  }

  async function editConnection(action) {
    editorButtons.forEach(button => { button.disabled = true; });
    editorStatus.hidden = false;
    editorStatus.textContent = '正在处理模型配置。';
    try {
      editorStatus.textContent = await action();
    } catch (exc) {
      editorStatus.textContent = /^[\u3400-\u9fff]/.test(exc.message) ? exc.message
        : '无法处理模型配置。请检查字段格式、接口地址和本机服务。';
    } finally {
      editorButtons.forEach(button => { button.disabled = false; });
    }
  }

  function connectionAddress() {
    return {base_url: fields.connection_url.value.trim(), api_key_env: fields.connection_key_env.value.trim()};
  }

  byId('launch-read-model').addEventListener('click', () => editConnection(async () => {
    const query = new URLSearchParams({model_config: fields.model_config.value, model_profile: fields.model_profile.value});
    const profile = await request('/api/models/edit?' + query);
    fields.connection_name.value = profile.name;
    fields.connection_url.value = profile.base_url;
    fields.connection_model.value = profile.model;
    fields.connection_window.value = profile.context_window;
    fields.connection_key_env.value = profile.api_key_env;
    fields.connection_stream.checked = profile.stream_only;
    fields.connection_shared.checked = false;
    return '已载入所选 Profile。保存后写到 models.local.json。';
  }));
  byId('launch-find-models').addEventListener('click', () => editConnection(async () => {
    ({models: discoveredModels} = await request('/api/models/discover', connectionAddress()));
    byId('launch-discovered-models').replaceChildren(...discoveredModels.map(model => {
      const option = element('option');
      option.value = model.id;
      if (model.context_window) option.label = tokenSize(model.context_window) + ' token';
      return option;
    }));
    return discoveredModels.length ? `找到 ${discoveredModels.length} 个模型，可在模型 ID 里选择。` : '接口未返回模型。';
  }));
  fields.connection_model.addEventListener('change', () => {
    const selected = discoveredModels.find(model => model.id === fields.connection_model.value);
    if (selected?.context_window) fields.connection_window.value = selected.context_window;
  });
  byId('launch-save-model').addEventListener('click', () => editConnection(async () => {
    const window = Number(fields.connection_window.value);
    if (!Number.isSafeInteger(window) || window < 1) throw new Error('请填写正整数的上下文窗口。');
    const selection = await request('/api/models/configure', {
      ...connectionAddress(), name: fields.connection_name.value.trim(), model: fields.connection_model.value.trim(),
      context_window: window, stream_only: fields.connection_stream.checked, update_shared: fields.connection_shared.checked,
    });
    configure(await request('/api/options'));
    fields.model_config.value = selection.model_config;
    setConfigProfiles(selection.model_profile);
    modelChanged();
    fields.connection_shared.checked = false;
    return '已保存到 models.local.json 并选中该 Profile。现在可以点「测一下」。';
  }));

  async function showEstimate() {
    if (!fields.repo.reportValidity() || !fields.small_window.reportValidity() || !fields.big_window.reportValidity()) return;
    showLaunchError('launch-error');
    estimating = true;
    updateConfirm();
    const output = byId('launch-estimate');
    output.textContent = '正在估算';
    const {test_command, ...data} = spec();
    const isCurrent = () => data.model_config === fields.model_config.value && data.model_profile === fields.model_profile.value;
    try {
      const report = await request('/api/estimate?' + new URLSearchParams(data));
      if (!isCurrent()) return;
      const list = element('ul', undefined, 'launch-estimate-groups');
      for (const group of report.groups) {
        const fit = group.fits === false ? ' · 大窗口装不下整个仓库' : '';
        const cost = report.free ? '' : ` · ${money(group.estimated_usd)}`;
        list.append(element('li', `${groupName(group.group)} · 约 ${group.estimated_calls} 次调用${cost}${fit}`));
      }
      const calls = report.groups.reduce((count, group) => count + group.estimated_calls, 0);
      const detail = report.free ? `预计约 ${calls} 次模型调用，${noPriceLabel(report)}。耗时随模型速度和任务而变。`
        : `预计花费 ${money(report.estimated_usd)}。`;
      output.replaceChildren(element('p', `仓库约 ${number.format(report.repo_tokens)} token。${detail}`), list);
      refreshTerms();
    } catch (exc) {
      if (isCurrent()) {
        output.replaceChildren();
        showLaunchError('launch-error', launchErrorText(exc));
      }
    } finally {
      estimating = false;
      updateConfirm();
    }
  }

  function showHistory(jobs) {
    if (!selected && jobs.length) choose(jobs[0].kind, jobs[0].id, false);
    const key = JSON.stringify([jobs, selected]);
    if (key === historyKey) return;
    historyKey = key;
    const list = byId('launch-jobs');
    if (!jobs.length) {
      list.replaceChildren(quiet('暂无任务。'));
      return;
    }
    list.replaceChildren(...jobs.map(job => {
      const item = button(undefined, () => choose(job.kind, job.id, true), 'launch-history-item');
      item.setAttribute('aria-current', String(selected?.id === job.id));
      const date = new Date(job.created_at * 1000).toLocaleString('zh-CN');
      const kind = job.kind === 'batch' ? `批量任务 · ${job.task_count} 题` : '自己的任务';
      item.append(element('strong', job.title ?? job.source),
                  element('small', `${kind} · ${runStatus[job.status][1]} · ${date}`));
      return item;
    }));
  }

  function choose(kind, id, focus = false) {
    const showHeading = () => {
      if (!focus) return;
      const heading = byId(kind === 'batch' ? 'batch-job-title' : 'launch-job-title');
      heading.tabIndex = -1;
      heading.focus({preventScroll: true});
      heading.scrollIntoView({block: 'start'});
    };
    if (selected?.id === id && selected.kind === kind) {
      showHeading();
      return;
    }
    selected = {kind, id};
    byId('launch-job').hidden = kind !== 'compare';
    byId('batch-job').hidden = kind !== 'batch';
    if (kind === 'batch') batchView.reset();
    else {
      compareKey = undefined;
      byId('launch-job-title').textContent = '自己的任务';
      byId('launch-job-status').textContent = '正在读取任务';
      for (const name of ['launch-outcome', 'launch-cancel', 'launch-report-link']) byId(name).hidden = true;
      for (const name of ['launch-lanes', 'launch-trace', 'launch-cost']) byId(name).replaceChildren();
    }
    showHeading();
    refresh();
  }

  function drawCompare(job, report) {
    const free = job.spec.free === true;
    const cap = job.spec.budget_usd;
    const cost = job.ledger.cost_usd;
    const meter = byId('launch-cost-meter');
    byId('launch-job-title').textContent = job.spec.source || '自己的任务';
    const harness = options?.kernels.find(item => item.name === job.spec.kernel)?.label ?? job.spec.kernel;
    byId('launch-job-status').textContent = [runStatus[job.status][1], harness, job.spec.model_profile]
      .filter(Boolean).join(' · ');
    const calls = `${number.format(job.ledger.calls)} 次调用`;
    byId('launch-cost').textContent = free ? `${calls} · ${noPriceLabel(job.spec)}` : `已花费 ${money(cost)} / $${cap} · ${calls}`;
    meter.hidden = free;
    if (!free) {
      meter.max = cap || 1;
      meter.value = Math.min(cost, cap);
    }
    cancel.hidden = done.has(job.status) || job.status === 'cancelling';
    const meta = {small: job.spec.small_window, big: job.spec.big_window};
    const runs = report?.groups || job.lanes;
    byId('launch-lanes').replaceChildren(...runs.map(run => runCard(run, meta,
      {collapseAnswer: Boolean(report), liveChart: true, free})));
    byId('launch-trace').replaceChildren(traceView(runs.find(run => run.group === 'C')));
    const outcome = byId('launch-outcome');
    outcome.hidden = !report;
    if (report) {
      const link = byId('launch-report-link');
      link.href = job.report_md;
      link.hidden = false;
      outcome.replaceChildren(element('p', taskTakeaway({type: taskType(job.spec.mode)}, runs), 'case-takeaway'),
                              reportDetails(report, free));
    }
    refreshTerms();
  }

  async function refresh() {
    if (polling) return;
    clearTimeout(poll);
    polling = true;
    try {
      if (!options || reconnected) {
        const updated = await request('/api/options');
        if (JSON.stringify(options) !== JSON.stringify(updated)) configure(updated);
      }
      const {jobs} = await request('/api/jobs');
      showHistory(jobs);
      const current = selected;
      if (current?.kind === 'batch') {
        const job = await request(`/api/batches/${current.id}`);
        if (current === selected) {
          const key = batchView.draw(job);
          if (!batchView.hasReport(key)) {
            const report = await request(job.report);
            if (current === selected) batchView.drawReport(report, key, job.status !== 'completed');
          }
        }
      } else if (current?.kind === 'compare') {
        const job = await request(`/api/jobs/${current.id}`);
        const key = `${current.id}/${job.status}`;
        if (current === selected && compareKey !== key) {
          const report = done.has(job.status) && job.report ? await request(job.report) : null;
          if (current === selected) {
            drawCompare(job, report);
            if (done.has(job.status)) compareKey = key;
          }
        }
      }
      connection.hidden = true;
      reconnected = false;
    } catch (exc) {
      if (exc.status === 404 && selected) {
        showLaunchError(selected.kind === 'batch' ? 'batch-job-error' : 'launch-error', launchErrorText(exc));
      } else {
        connection.textContent = '连接断开，正在重试';
        connection.hidden = false;
        reconnected = true;
      }
    } finally {
      polling = false;
      poll = setTimeout(refresh, 2000);
    }
  }

  async function act(action) {
    if (!selected || acting) return;
    const {kind, id} = selected;
    const control = byId(kind === 'batch' ? `batch-${action}` : 'launch-cancel');
    const errorId = kind === 'batch' ? 'batch-job-error' : 'launch-error';
    acting = true;
    control.disabled = true;
    showLaunchError(errorId);
    try {
      await request(`/api/${kind === 'batch' ? 'batches' : 'jobs'}/${id}/${action}`, {});
      await refresh();
    } catch (exc) {
      showLaunchError(errorId, launchErrorText(exc));
    } finally {
      acting = false;
      control.disabled = false;
    }
  }

  for (const radio of document.querySelectorAll('[name="launch-mode"]')) {
    radio.addEventListener('change', () => {
      form.hidden = radio.value !== 'compare';
      byId('batch-form').hidden = radio.value !== 'batch';
      refreshTerms();
    });
  }
  fields.mode.addEventListener('change', updateMode);
  for (const size of ['small_window', 'big_window']) fields[size].addEventListener('input', updateWindows);
  fields.model_config.addEventListener('change', () => {
    setConfigProfiles();
    modelChanged();
  });
  fields.model_profile.addEventListener('change', modelChanged);
  fields.kernel.addEventListener('change', updateConfirm);
  for (const input of fields.groups) input.addEventListener('change', updateConfirm);
  fields.budget_usd.addEventListener('input', () => { confirm.checked = false; updateConfirm(); });
  confirm.addEventListener('change', updateConfirm);
  modelTest.addEventListener('click', async () => {
    const selection = {name: fields.model_profile.value, model_config: fields.model_config.value};
    testing = true;
    updateConfirm();
    try {
      await showModelTest(request, selection, modelResult, () =>
        selection.name === fields.model_profile.value && selection.model_config === fields.model_config.value);
    } finally {
      testing = false;
      updateConfirm();
    }
  });
  estimateButton.addEventListener('click', showEstimate);
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (start.disabled) return;
    starting = true;
    showLaunchError('launch-error');
    updateConfirm();
    try {
      const data = spec();
      if (!model().free) data.confirm_cost = true;
      const job = await request('/api/jobs', data);
      confirm.checked = false;
      choose('compare', job.id, true);
    } catch (exc) {
      showLaunchError('launch-error', launchErrorText(exc));
    } finally {
      starting = false;
      updateConfirm();
    }
  });
  cancel.addEventListener('click', () => act('cancel'));
  updateMode();
  updateWindows();
  updateConfirm();
  refresh();
}
