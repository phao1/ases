function showLaunchError(id, text = '') {
  const node = byId(id);
  node.textContent = text;
  node.hidden = !text;
}

function launchErrorText(error) {
  const message = error.message?.trim() || '门户服务未返回错误详情。';
  if (/^[\u3400-\u9fff]/.test(message)) return message;
  const maximum = message.match(/^Budget exceeds the portal maximum of (\$[\d.]+)$/);
  if (maximum) return `费用上限超过当前门户允许的 ${maximum[1]}。请调低金额。`;
  if (message.startsWith('ASES_WORK_DIR')) return 'ASES_WORK_DIR 配置有误。请将它设为 ASES 仓库和任务运行目录之外的可写目录。';
  if (message.startsWith('bwrap isolation is unavailable')) return '隔离方式不可用。请选「自动」，或安装 bubblewrap 并启用非特权用户命名空间。';
  if (message === 'Invalid Git ref') return '代码版本格式不正确。请填写不含空格的分支、标签或提交，或留空使用当前版本。';
  if (message === 'The repository must be a readable directory') return '代码仓库路径无法读取。请填写门户所在电脑上的可读目录，或提供 Git 仓库地址。';
  if (message === 'The small window cannot exceed the big window') return '小窗口不能大于大窗口。请调整两个窗口的大小。';
  const windowLimit = message.match(/^(\w+) window (\d+) must be positive and within the model profile .+ limit of (\d+) tokens$/);
  if (windowLimit) {
    const [, group, requested, limit] = windowLimit;
    const label = ['B', 'B0'].includes(group) ? '大窗口' : '小窗口';
    return `${label}设为 ${requested} token，所选模型上限为 ${limit} token。请调小窗口或换一个模型。`;
  }
  if (error.status === 413) return '任务内容过长。请缩短需求或问题描述后再提交。';
  if (error.status === 403) return `门户拒绝了这个请求（HTTP 403）。请通过启动门户时显示的地址打开页面。${message}`;
  return error.status ? `门户返回 HTTP ${error.status}。${message}` : message;
}

function showSubmitError(form, id, error) {
  showLaunchError(id, launchErrorText(error));
  const field = error.field ? form.elements.namedItem(error.field) : null;
  const alert = byId(id);
  alert.tabIndex = -1;
  (field?.focus ? field : field?.[0] ?? alert).focus();
}

function noPriceLabel(model) {
  return model.pricing_unknown ? '未配置单价' : '免费';
}

function configureModel(select, profiles, defaultProfile, previous) {
  const values = profiles.map(model => [model.name, [
    model.label, model.builtin && '内置', `${tokenSize(model.window)} token`, model.modalities?.includes('image') && '图像输入',
    model.stream_only && 'SSE', model.free && noPriceLabel(model),
  ].filter(Boolean).join(' · ')]);
  const current = values.some(([name]) => name === previous) ? previous : defaultProfile;
  selectOptions(select, values, current);
}

function configureModelSources(select, sources, previous) {
  const current = sources.some(source => source.id === previous && !source.issue) ? previous : 'default';
  selectOptions(select, sources.map(source => [source.id,
    source.issue ? `${source.label}（${source.issue}）` : source.label,
  ]), current);
  for (const option of select.options) {
    option.disabled = Boolean(sources.find(source => source.id === option.value).issue);
  }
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
  const editorFields = Object.fromEntries([...editor.querySelectorAll('[name]')].map(input => [input.name, input]));
  const editorStatus = byId('launch-model-editor-status');
  const editorButtons = [...editor.querySelectorAll('button')];
  const platformPanel = byId('launch-platform-eval');
  const configureButtons = [...document.querySelectorAll('[data-configure-model]')];
  const importModels = byId('launch-import-models');
  let discoveredModels = [];
  let discoveredAddress;
  let storedKeyProfile;
  const cancel = byId('launch-cancel');
  const connection = byId('launch-connection');
  const done = new Set(['completed', 'failed', 'cancelled', 'budget_exhausted', 'interrupted']);
  let selected;
  let options;
  let poll, polling = false, reconnected = false;
  let starting = false, acting = false, testing = false, estimating = false;
  let historyKey, compareKey, evalKey, evalFinished, evalRead;
  const onPlatform = kind => kind === 'eval' || kind === 'ablation';
  const runTone = {completed: 'good', failed: 'bad', cancelled: 'idle', budget_exhausted: 'warn', interrupted: 'warn'};

  async function request(path, data) {
    const init = data === undefined ? {} : {
      method: 'POST', headers: {'Content-Type': 'application/json', 'X-ASES-Portal': '1'},
      body: JSON.stringify(data),
    };
    let response;
    try {
      response = await fetch(path, init);
    } catch {
      throw new Error('浏览器未收到门户服务的响应。请确认 ASES 门户进程仍在运行，再刷新页面。');
    }
    const body = await response.json().catch(() => null);
    if (!body || typeof body !== 'object' || Array.isArray(body)) {
      const error = new Error(`门户接口返回了非 JSON 响应（HTTP ${response.status}）。请确认当前地址是 ASES 门户的服务地址。`);
      error.status = response.status;
      throw error;
    }
    if (!response.ok) {
      const error = new Error(typeof body.error === 'string' && body.error ? body.error : `门户服务未返回错误详情（HTTP ${response.status}）。`);
      error.status = response.status;
      error.field = body.field;
      throw error;
    }
    return body;
  }

  const batchForm = mountBatchForm(request, choose);
  const batchView = mountBatchView(act);
  const platformView = mountEvalPlatform(request, choose);
  const experiments = mountExperiments(request, choose);
  const evalView = mountEvalJob(request, (kind, id) => choose(kind, id, true), () => {
    // A fast retry can finish with exactly the same result before the next poll.
    evalKey = evalFinished = undefined;
    return refresh();
  });
  byId('launch-back').addEventListener('click', () => {
    selected = undefined;
    for (const id of ['launch-job', 'batch-job', 'eval-job']) byId(id).hidden = true;
    byId('launch-back').hidden = true;
    byId('launch-new').hidden = false;
    document.querySelector('[name="suite-source"]:checked').focus();
    refresh();
  });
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
    fields.prompt.placeholder = qa
      ? '例如，订单总价在哪里计算？请列出相关文件和函数。'
      : '例如，修复空购物车结算时报错的问题，并补一个测试。';
    byId('launch-mode-hint').textContent = qa
      ? '只读代码并回答问题。选择「整仓一次读入」时，系统会把符合条件的源码和问题一起发给模型。'
      : '各组在独立的仓库副本里修改代码。结果页会显示改动，原仓库保持不变。';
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
    hint.textContent = source.label === 'models.example.json' ? '示例配置使用占位地址。请先设置可用的模型接口。' : '';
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

  function configure(updated, selection) {
    const first = !options;
    options = updated;
    batchForm(options, selection);
    const previousConfig = fields.model_config.value;
    configureModelSources(fields.model_config, options.model_configs, selection?.model_config ?? previousConfig);
    setConfigProfiles(selection?.model_profile ?? (previousConfig === fields.model_config.value ? fields.model_profile.value : undefined));
    configureKernel(fields.kernel, byId('launch-kernel-hints'), options, fields.kernel.value);
    const remote = !platformPanel.hidden || !byId('experiment-builder').hidden;
    editor.hidden = !options.can_edit_models || remote;
    for (const control of configureButtons) control.hidden = !options.can_edit_models;
    byId('launch-first-run').hidden = remote || options.model_configs.some(source =>
      source.label !== 'models.example.json' && source.model_profiles.some(item => item.name !== 'deepseek-flash'));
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
    const buttons = [...editorButtons, ...configureButtons];
    buttons.forEach(button => { button.disabled = true; });
    editorStatus.hidden = false;
    editorStatus.textContent = '正在处理模型配置。';
    try {
      editorStatus.textContent = await action();
    } catch (exc) {
      editorStatus.textContent = /^[\u3400-\u9fff]/.test(exc.message) ? exc.message
        : '无法处理模型配置。请检查字段格式、接口地址和本机服务。';
    } finally {
      buttons.forEach(button => { button.disabled = false; });
    }
  }

  function updateConnectionAuth() {
    const auth = editorFields.connection_auth.value;
    byId('launch-connection-key').hidden = auth !== 'key';
    byId('launch-connection-key-env').hidden = auth !== 'env';
    if (auth !== 'key') editorFields.connection_key.value = '';
  }
  editorFields.connection_auth.addEventListener('change', () => {
    updateConnectionAuth();
    clearDiscoveredModels();
  });

  function clearDiscoveredModels() {
    discoveredModels = [];
    importModels.hidden = true;
    byId('launch-discovered-models').replaceChildren();
  }
  editorFields.connection_url.addEventListener('input', clearDiscoveredModels);

  function connectionAddress(discover = false) {
    const address = {base_url: editorFields.connection_url.value.trim()};
    const auth = editorFields.connection_auth.value;
    if (auth === 'key') {
      address.api_key = editorFields.connection_key.value.trim();
      if (!address.api_key) throw new Error('请输入 API Key。');
    } else if (auth === 'env') {
      address.api_key_env = editorFields.connection_key_env.value.trim();
      if (!address.api_key_env) throw new Error('请输入密钥环境变量名。');
    } else if (auth === 'file') {
      if (discover) throw new Error('读取模型列表时请选择无需密钥、输入 API Key 或从环境变量读取。');
      if (storedKeyProfile !== editorFields.connection_name.value.trim()) {
        throw new Error('新 Profile 请单独选择鉴权方式。');
      }
    } else {
      address.api_key_env = '';
    }
    return address;
  }

  async function loadSelectedProfile() {
    const active = (form.hidden ? byId('batch-form') : form).elements;
    const query = new URLSearchParams({model_config: active.model_config.value, model_profile: active.model_profile.value});
    const profile = await request('/api/models/edit?' + query);
    clearDiscoveredModels();
    editorFields.connection_name.value = profile.name;
    editorFields.connection_url.value = profile.builtin ? '' : profile.base_url;
    editorFields.connection_model.value = profile.builtin ? '' : profile.model;
    editorFields.connection_window.value = profile.builtin ? '' : profile.context_window;
    editorFields.connection_key.value = '';
    editorFields.connection_key_env.value = profile.api_key_env;
    editorFields.connection_stream.checked = profile.stream_only;
    editorFields.connection_shared.checked = false;
    storedKeyProfile = profile.has_key_file ? profile.name : undefined;
    editorFields.connection_auth.querySelector('[value="file"]').disabled = !storedKeyProfile;
    editorFields.connection_auth.value = storedKeyProfile ? 'file' : profile.api_key_env ? 'env' : 'none';
    updateConnectionAuth();
    return profile.builtin ? '填写本地代理地址和模型信息，保存为本地 Profile。'
      : '已载入所选配置。保存后写到 models.local.json。';
  }

  for (const control of configureButtons) control.addEventListener('click', () => {
    editor.open = true;
    editor.querySelector('summary').focus();
    editConnection(loadSelectedProfile);
  });
  byId('launch-read-model').addEventListener('click', () => editConnection(loadSelectedProfile));
  byId('launch-find-models').addEventListener('click', () => editConnection(async () => {
    clearDiscoveredModels();
    const address = connectionAddress(true);
    const {models} = await request('/api/models/discover', address);
    if (address.base_url !== editorFields.connection_url.value.trim()) return '接口地址已更改，请重新读取模型列表。';
    discoveredModels = models;
    discoveredAddress = address.base_url;
    importModels.hidden = !models.length;
    byId('launch-discovered-models').replaceChildren(...discoveredModels.map(model => {
      const option = element('option');
      option.value = model.id;
      if (model.context_window) option.label = tokenSize(model.context_window) + ' token';
      return option;
    }));
    if (!models.length) return '接口未返回模型。';
    const missing = models.filter(model => !model.context_window).length;
    return `找到 ${models.length} 个模型，可导入全部或单独保存。${missing ? `有 ${missing} 个模型未报告窗口，可在上方填入缺省窗口。` : ''}`;
  }));
  editorFields.connection_model.addEventListener('change', () => {
    const selected = discoveredModels.find(model => model.id === editorFields.connection_model.value);
    if (selected?.context_window) editorFields.connection_window.value = selected.context_window;
  });
  async function saveConnection(data) {
    const selection = await request('/api/models/configure', {
      ...connectionAddress(), stream_only: editorFields.connection_stream.checked, ...data,
    });
    editorFields.connection_key.value = '';
    configure(await request('/api/options'), selection);
    modelChanged();
    await loadSelectedProfile();
    return selection;
  }
  importModels.addEventListener('click', () => editConnection(async () => {
    if (editorFields.connection_url.value.trim() !== discoveredAddress) throw new Error('请重新读取模型列表。');
    const window = Number(editorFields.connection_window.value);
    const {imported} = await saveConnection({models: discoveredModels, context_window: window || null});
    return `已导入 ${imported} 个模型。可在任务表单中切换模型并点「测一下」。`;
  }));
  byId('launch-save-model').addEventListener('click', () => editConnection(async () => {
    const window = Number(editorFields.connection_window.value);
    if (!Number.isSafeInteger(window) || window < 1) throw new Error('请填写正整数的上下文窗口。');
    await saveConnection({
      name: editorFields.connection_name.value.trim(), model: editorFields.connection_model.value.trim(),
      context_window: window, update_shared: editorFields.connection_shared.checked,
    });
    return '已保存到 models.local.json 并选中该模型配置。现在可以点「测试模型」。';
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
        showSubmitError(form, 'launch-error', exc);
      }
    } finally {
      estimating = false;
      updateConfirm();
    }
  }

  function showHistory(jobs) {
    const key = JSON.stringify([jobs, selected]);
    if (key === historyKey) return;
    historyKey = key;
    const list = byId('launch-jobs');
    if (!jobs.length) {
      list.replaceChildren(quiet('这里还没有任务。启动第一条任务后，进度会显示在这里。'));
      return;
    }
    list.replaceChildren(...jobs.map(job => {
      const item = button(undefined, () => choose(job.kind, job.id, true), 'launch-history-item');
      item.setAttribute('data-job-id', job.id);
      item.setAttribute('aria-current', String((selected?.group ?? selected?.id) === job.id));
      const date = new Date(job.created_at * 1000).toLocaleString('zh-CN');
      const kind = job.experiment_key ? '平台预设实验' : job.kind === 'ablation' ? '平台自选评测 · 方案对比'
        : job.kind === 'eval' ? '平台自选评测' : job.kind === 'batch' ? `本机评测集 · ${job.task_count} 题` : '仓库任务';
      const status = job.runner_fault ? '平台未能获取程序包' : onPlatform(job.kind) ? evalStatus(job.status) : runStatus[job.status][1];
      const tone = job.runner_fault ? 'bad' : onPlatform(job.kind) ? evalTone(job.status) : runTone[job.status] ?? 'run';
      const line = element('small', undefined, 'launch-history-status');
      line.append(element('span', status, 'dot dot-' + tone), document.createTextNode(kind));
      const title = (job.title ?? job.source).replace(/（ases-[0-9a-f]{12}）/, '');
      item.append(element('strong', onPlatform(job.kind) ? suiteDisplay(title) : title), line, element('small', date));
      return item;
    }));
  }

  function choose(kind, id, focus = false) {
    const showHeading = () => {
      if (!focus) return;
      const heading = byId(onPlatform(kind) ? 'eval-job-title' : kind === 'batch' ? 'batch-job-title' : 'launch-job-title');
      heading.tabIndex = -1;
      heading.focus({preventScroll: true});
      scrollTo({top: 0});
    };
    if (selected?.id === id && selected.kind === kind) {
      showHeading();
      return;
    }
    selected = {kind, id};
    byId('launch-new').hidden = true;
    byId('launch-back').hidden = false;
    byId('launch-job').hidden = kind !== 'compare';
    byId('batch-job').hidden = kind !== 'batch';
    byId('eval-job').hidden = !onPlatform(kind);
    if (onPlatform(kind)) {
      evalView.reset();
      evalKey = evalFinished = undefined;
    } else if (kind === 'batch') batchView.reset();
    else {
      compareKey = undefined;
      byId('launch-job-title').textContent = '仓库任务';
      byId('launch-job-status').textContent = '正在读取任务';
      showLaunchError('launch-job-error');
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
    byId('launch-job-title').textContent = job.spec.source || '仓库任务';
    const harness = options?.kernels.find(item => item.name === job.spec.kernel)?.label ?? job.spec.kernel;
    byId('launch-job-status').textContent = [runStatus[job.status][1], harness, job.spec.model_profile]
      .filter(Boolean).join(' · ');
    if (job.status === 'failed' && job.error) showLaunchError('launch-job-error', job.error);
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
      } else if (onPlatform(current?.kind) && !(evalFinished && Date.now() - evalRead < 15000)) {
        const job = await request(`/api/jobs/${current.id}`);
        if (current !== selected) return;
        const key = JSON.stringify(job);
        if (key !== evalKey) {
          selected.group = job.group;
          evalView.draw(job);
          evalKey = key;
        } else evalView.tick();
        const reading = (job.arms ?? [job]).some(arm => arm.rounds.some(row => row.reads?.some(read => read.pending)));
        evalFinished = reading || ['waiting', 'running'].includes(job.diagnosis?.status) ? undefined : job.finished_at;
        evalRead = Date.now();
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
        showLaunchError(onPlatform(selected.kind) ? 'eval-job-error' : selected.kind === 'batch' ? 'batch-job-error' : 'launch-job-error', launchErrorText(exc));
      } else {
        connection.textContent = exc.status ? `${launchErrorText(exc)} 正在重试。`
          : '连接断开，正在重试。请确认 ASES 门户进程仍在运行。';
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
    const errorId = kind === 'batch' ? 'batch-job-error' : 'launch-job-error';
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

  function updateLaunchMode() {
    const source = document.querySelector('[name="suite-source"]:checked').value;
    const external = source === 'eval-platform' || source === 'experiment';
    form.hidden = source !== 'compare';
    byId('batch-form').hidden = source !== 'local';
    platformView(source === 'eval-platform');
    experiments(source === 'experiment');
    editor.hidden = external || !options?.can_edit_models;
    const customModel = options?.model_configs.some(source => source.label !== 'models.example.json'
      && source.model_profiles.some(item => item.name !== 'deepseek-flash'));
    byId('launch-first-run').hidden = external || !options || customModel;
    refreshTerms();
  }
  for (const radio of document.querySelectorAll('[name="suite-source"]')) {
    radio.addEventListener('change', updateLaunchMode);
  }
  updateLaunchMode();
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
      showSubmitError(form, 'launch-error', exc);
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
