function mountEvalPlatform(request, choose) {
  const panel = byId('launch-platform-eval');
  const form = byId('eval-platform-form');
  const fields = form.elements;
  const status = byId('eval-platform-status');
  const start = byId('eval-start');
  const refreshCatalog = byId('eval-load-catalog');
  const connection = byId('eval-connection');
  const settingsForm = byId('eval-connection-form');
  const settingsFields = settingsForm.elements;
  const feedback = byId('eval-connection-feedback');
  const steps = byId('eval-connection-steps');
  const testConnection = byId('eval-test-connection');
  const saveConnection = byId('eval-save-connection');
  const firstSuite = 'perf-acceptance', firstTask = 'expr-try-catch-errors';  // the platform guide's example
  const manualTask = '*';
  let catalog, settings, retrySubmission, settingAction;
  let loading = false, loadingSettings = false, submitting = false;
  const split = value => value.trim().split(/[,，\s]+/).filter(Boolean);
  const selection = () => fields.eval_set.value;
  const recall = () => { try { return JSON.parse(localStorage.getItem('ases-eval-last')) ?? {}; } catch { return {}; } };
  const remember = value => { try { localStorage.setItem('ases-eval-last', JSON.stringify(value)); } catch { /* private window */ } };
  const isAses = () => fields.program.value === 'ases';
  const selectedModel = () => fields.model_choice.value || fields.model.value.trim();

  function updateButtons() {
    const saving = settingAction === 'save';
    start.disabled = saving || loading || submitting || !catalog || !selection() || (!isAses() && !fields.version.value) || !selectedModel();
    refreshCatalog.disabled = saving || loading;
    testConnection.disabled = Boolean(settingAction);
    saveConnection.disabled = Boolean(settingAction) || loading || submitting;
  }

  function updateManualModel() {
    const manual = !fields.model_choice.value;
    byId('eval-manual-model').hidden = !manual;
    fields.model.disabled = !manual;
    fields.model.required = manual;
    updateButtons();
  }

  function updateManualTasks() {
    const manual = fields.task_choice.value === manualTask;
    byId('eval-manual-tasks').hidden = !manual;
    fields.tasks.disabled = !manual;
    fields.tasks.required = manual;
  }

  async function loadTasks() {
    const suite = selection();
    const row = catalog?.suites.find(item => item.slug === suite);
    if (!row) return;
    const whole = ['', row.task_count == null ? '整套题' : `整套题（${row.task_count} 题）`];
    const manual = [manualTask, '自己填题目编号…'];
    selectOptions(fields.task_choice, [whole, manual], manualTask);
    updateManualTasks();
    try {
      const {short_ids: ids} = await request('/api/eval/tasks?' + new URLSearchParams({suite}));
      // Keep what the user chose or typed while the list was loading.
      if (suite !== selection() || fields.task_choice.value !== manualTask || fields.tasks.value || !ids.length) return;
      const saved = recall();
      const initial = [saved.suite === suite ? saved.task : undefined, firstTask, ids[0]].find(id => ids.includes(id));
      selectOptions(fields.task_choice, [whole, manual, ...ids.map(id => [id, id])], initial);
      updateManualTasks();
    } catch { /* The task number can still be typed. */ }
  }

  function updateProgramsAndModels(keepSelection = false) {
    if (!catalog) return;
    const automatic = isAses();
    const engine = automatic ? 'opencode' : fields.agent_engine.value;
    byId('eval-engine-field').hidden = automatic;
    fields.agent_engine.disabled = automatic;
    byId('eval-program-field').hidden = automatic;
    start.textContent = automatic ? '开始评测 ASES' : '开始评测';
    byId('eval-start-hint').hidden = !automatic;
    const versions = catalog.versions.filter(row => {
      const name = typeof row.engine === 'string' ? row.engine.toLowerCase() : '';
      return !name || (name === 'cc' ? 'claude-code' : name) === engine;
    });
    const version = keepSelection && versions.some(row => row.label === fields.version.value && !row.binary_missing)
      ? fields.version.value : catalog.default_versions[engine] ?? '';
    const programs = versions.map(row => {
      const label = row.alias ? `${row.label} · ${row.alias}` : row.label;
      return [row.label, row.binary_missing ? `${label}（未上传程序）` : label];
    });
    if (programs.length && !version) programs.unshift(['', '请选择程序']);
    selectOptions(fields.version, programs, version);
    fields.version.hidden = !versions.length;
    fields.version.disabled = automatic || !versions.length;
    byId('eval-version-hint').hidden = versions.length > 0;

    const models = catalog.models[engine];
    const oldModel = fields.model_choice.value;
    const last = recall().model;
    const previous = keepSelection && (!oldModel || models.some(row => row.id === oldModel)) ? oldModel
      : models.some(row => row.id === last) ? last : undefined;
    const choices = models.map(row => {
      const recent = row.last_used ? `最近 ${row.last_used}` : '最近使用日期未知';
      const uses = row.run_count ? [`用过 ${row.run_count} 次`, recent] : [];
      return [row.id, [row.id, ...uses, row.local && '本机配置'].filter(Boolean).join(' · ')];
    });
    selectOptions(fields.model_choice, [...choices, ['', '手动填写…']], previous);
    updateManualModel();
  }

  function clearTasks() {
    fields.tasks.value = '';
    fields.task_choice.replaceChildren();
    updateManualTasks();
  }

  function showFeedback(message) {
    feedback.textContent = message;
    feedback.hidden = !message;
  }

  function updateCredential() {
    const auth = settingsFields.auth.value;
    const input = settingsFields.credential;
    input.disabled = auth === 'none';
    const reuse = settings?.source === 'local' && settings.has_credential && auth === settings.auth
      && settings.base_url === settingsFields.base_url.value;
    input.placeholder = input.disabled ? '' : reuse ? '已保存，可留空沿用'
      : auth === 'cookie' ? '粘贴完整的 Cookie' : '粘贴平台发给你的凭据';
    if (input.disabled) input.value = '';
  }

  function showSettings(saved) {
    settings = saved;
    connection.hidden = false;
    connection.open = !saved.configured;
    settingsFields.base_url.value = saved.base_url;
    settingsFields.auth.value = saved.auth;
    settingsFields.ca_file.value = saved.ca_file;
    settingsFields.credential.value = '';
    const sources = {
      local: '当前使用本机保存的设置。',
      environment: '当前使用环境变量中的设置。环境变量优先于本机保存的设置。',
      startup: '当前使用启动门户时指定的设置。启动设置优先于本机保存的设置。',
    };
    const source = byId('eval-connection-source');
    source.textContent = sources[saved.source] ?? '';
    source.hidden = !source.textContent;
    byId('eval-connection-auth').open = saved.auth !== 'none' || Boolean(saved.ca_file);
    status.textContent = saved.issue || (saved.configured ? '' : '第一次使用，请先填评测平台的地址。填一次就会记住。');
    updateCredential();
  }

  async function loadSettings() {
    if (loadingSettings) return;
    loadingSettings = true;
    status.textContent = '正在读取连接设置。';
    try {
      showSettings(await request('/api/eval/settings'));
      if (settings.configured) await loadCatalog();
    } catch (error) {
      if (error.status === 403) {
        settings = {configured: true};
        await loadCatalog();
      } else {
        status.textContent = launchErrorText(error);
      }
    } finally {
      loadingSettings = false;
    }
  }

  async function loadCatalog() {
    if (loading) return;
    const keepSelection = Boolean(catalog) && !form.hidden;
    loading = true;
    updateButtons();
    status.textContent = '正在读取平台上的评测集和模型。';
    try {
      catalog = await request('/api/eval/catalog');
      const suites = catalog.suites.filter(row => typeof row.slug === 'string' && row.slug);
      if (!suites.length) {
        status.textContent = '平台返回了 0 套评测集。请在平台添加评测集后刷新。';
        form.hidden = true;
        clearTasks();
        return;
      }
      const current = suites.some(row => row.slug === selection()) ? selection() : undefined;
      const selected = [current, recall().suite, firstSuite].find(slug => suites.some(row => row.slug === slug));
      selectOptions(fields.eval_set, suites.map(row => [row.slug,
        [row.name || row.slug, row.task_count == null ? null : `${row.task_count} 题`].filter(Boolean).join(' · ')]), selected);
      if (!current) {
        clearTasks();
        loadTasks();
      }
      updateProgramsAndModels(keepSelection);
      form.hidden = false;
      status.textContent = `已连接平台，共 ${suites.length} 套评测集。`;
      if (catalog.history_issue) status.textContent += ' 暂时读不到评测记录，仍可选择或手动填写模型。';
    } catch (error) {
      catalog = undefined;
      form.hidden = true;
      if (settings && !connection.hidden) connection.open = true;
      status.textContent = launchErrorText(error);
    } finally {
      loading = false;
      updateButtons();
    }
  }

  async function sendSettings(save) {
    if (settingAction || !settingsForm.reportValidity()) return;
    const data = Object.fromEntries(['base_url', 'auth', 'credential', 'ca_file']
      .map(name => [name, settingsFields[name].value]));
    settingAction = save ? 'save' : 'test';
    updateButtons();
    for (const field of settingsFields) field.readOnly = true;
    settingsFields.auth.disabled = true;
    if (!save) steps.hidden = true;
    showFeedback(save ? '正在保存连接设置。' : '正在测试连接。');
    try {
      if (save) {
        const saved = await request('/api/eval/settings', data);
        if (settings?.base_url !== saved.base_url) {
          catalog = undefined;
          retrySubmission = undefined;
          fields.eval_set.replaceChildren();
          fields.model.value = '';
          clearTasks();
        }
        showSettings(saved);
        showFeedback(saved.source === 'local' ? '连接设置已保存。' : '本机设置已保存。当前仍使用优先的启动设置。');
        if (saved.configured) await loadCatalog();
      } else {
        const result = await request('/api/eval/settings/test', data);
        steps.replaceChildren(...result.steps.map(step => {
          const row = element('li');
          row.dataset.step = step.id;
          row.dataset.ok = String(step.ok);
          row.append(element('strong', step.ok ? '通过' : '未通过', step.ok ? 'check-pass' : 'check-fail'),
            ` · ${step.label} · ${step.reason}`);
          return row;
        }));
        showFeedback('');
        steps.hidden = false;
      }
    } catch (error) {
      showFeedback(launchErrorText(error));
    } finally {
      for (const field of settingsFields) field.readOnly = false;
      settingsFields.auth.disabled = false;
      settingAction = undefined;
      updateButtons();
    }
  }

  testConnection.addEventListener('click', () => sendSettings(false));
  settingsForm.addEventListener('submit', event => {
    event.preventDefault();
    if (!saveConnection.disabled) sendSettings(true);
  });
  settingsFields.auth.addEventListener('change', () => {
    settingsFields.credential.value = '';
    updateCredential();
  });
  settingsForm.addEventListener('input', () => {
    updateCredential();
    showFeedback('');
    steps.hidden = true;
  });
  refreshCatalog.addEventListener('click', () => settings ? loadCatalog() : loadSettings());
  for (const radio of fields.program) radio.addEventListener('change', () => updateProgramsAndModels());
  fields.agent_engine.addEventListener('change', () => updateProgramsAndModels());
  fields.version.addEventListener('change', updateButtons);
  fields.model_choice.addEventListener('change', updateManualModel);
  fields.model.addEventListener('input', updateButtons);
  fields.eval_set.addEventListener('change', () => {
    clearTasks();
    loadTasks();
    updateButtons();
  });
  fields.task_choice.addEventListener('change', () => {
    updateManualTasks();
    if (!fields.tasks.disabled) fields.tasks.focus();
  });

  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (start.disabled) return;
    submitting = true;
    updateButtons();
    showLaunchError('eval-submit-error');
    try {
      const rounds = fields.repeats.valueAsNumber;
      if (!Number.isInteger(rounds) || rounds < 1 || rounds > 10) {
        throw new Error('重复跑几轮须填写 1 到 10 的整数。');
      }
      const choice = fields.task_choice.value;
      const chosen = choice === manualTask ? split(fields.tasks.value) : choice ? [choice] : [];
      if (choice === manualTask && !chosen.length) throw new Error('请填写题目编号。');
      const program = isAses() ? {program: 'ases', agent_engine: 'opencode'}
        : {version: fields.version.value, agent_engine: fields.agent_engine.value};
      const data = {...program, source: 'eval-platform', suite: selection(),
                    model: selectedModel(), variant: fields.variant.value, repeats: Array.from({length: rounds}, (_, index) => index + 1),
                    tasks: chosen, start_judge: fields.start_judge.checked};
      if (fields.label.value.trim()) data.label = fields.label.value.trim();
      if (!data.tasks.length) {
        const suite = catalog.suites.find(row => row.slug === data.suite);
        const count = suite.task_count ?? (await request('/api/eval/tasks?' + new URLSearchParams({suite: data.suite}))).short_ids.length;
        if (!window.confirm(`确定要跑整套吗？共 ${count} 题`)) return;
      }
      const key = JSON.stringify(data);
      if (key !== retrySubmission?.key) {
        const bytes = crypto.getRandomValues(new Uint8Array(16));
        retrySubmission = {key, id: Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('')};
      }
      const {id} = await request('/api/batches', {...data, request_id: retrySubmission.id});
      retrySubmission = undefined;
      remember({suite: data.suite, task: chosen.length === 1 ? chosen[0] : undefined, model: data.model});
      choose('eval', id, true);
    } catch (error) {
      showSubmitError(form, 'eval-submit-error', error);
    } finally {
      submitting = false;
      updateButtons();
    }
  });

  return visible => {
    panel.hidden = !visible;
    if (visible && !settings) loadSettings();
  };
}

function evalStatus(value) {
  const labels = {uploading: '打包上传中', queued: '排队中', confirming: '核对平台是否收到任务', collecting: '等待逐题结果',
    running: '运行中', judging: '判题中', agent_done: '智能体已做完题', done: '已完成', partial: '部分完成',
    failed: '失败', aborted: '已中止', error: '出错'};
  return labels[value] ?? value ?? '—';
}

function drawEvalTask(job) {
  byId('eval-job-title').textContent = job.title;
  const automatic = job.spec.program === 'ases';
  const program = automatic ? `ASES（${job.spec.version}）` : job.spec.version;
  const engine = {opencode: 'OpenCode', 'claude-code': 'Claude Code'}[job.spec.agent_engine];
  byId('eval-job-status').textContent = [
    evalStatus(job.status), job.spec.eval_set, automatic ? null : engine, program, job.spec.model,
  ].filter(Boolean).join(' · ');
  const progress = byId('eval-job-progress');
  progress.hidden = !automatic;
  if (automatic) {
    const stages = ['uploading', 'queued', 'running', ...(job.spec.start_judge === false ? ['agent_done'] : ['judging', 'done'])];
    const current = {confirming: 'queued', collecting: 'judging'}[job.status] ?? job.status;
    progress.replaceChildren(...stages.map(stage => {
      const step = element('li', evalStatus(stage));
      if (stage === current) step.setAttribute('aria-current', 'step');
      return step;
    }));
  }
  showLaunchError('eval-job-error', job.can_sync || job.finished_at ? '' : '请恢复该任务原来的平台地址以继续同步。');
  const link = byId('eval-job-report');
  link.hidden = false;
  link.href = '/api/jobs/' + job.id + '/report';
  const sections = job.rounds.map(round => {
    const section = element('section', undefined, 'card');
    const run = round.run;
    section.append(element('h4', '第 ' + round.rep + ' 轮 · ' + evalStatus(round.status)));
    const info = [
      round.evaluation_id && '平台评测 #' + round.evaluation_id,
      run.resolved_count != null && '通过 ' + run.resolved_count + ' / ' + (run.task_count ?? '—') + ' 题',
      run.tokens_total != null && number.format(run.tokens_total) + ' token',
      run.tool_calls != null && run.tool_calls + ' 次工具调用',
      round.synced_at && '最近同步 ' + new Date(round.synced_at * 1000).toLocaleString('zh-CN'),
    ].filter(Boolean);
    if (info.length) section.append(element('p', info.join(' · ')));
    if (round.error || run.error) section.append(element('p', [round.error, run.error].filter(Boolean).join(' · '), 'launch-error'));
    if (round.attempts.length) {
      const wrap = element('div', undefined, 'table-wrap');
      wrap.append(batchTable(['题目', '状态', '判题结果'], round.attempts.map(row => [
        row.task?.short_id || row.task?.name || row.short_id || row.task?.id || row.task_id || row.id || '—', evalStatus(row.status),
        row.resolved === true || row.resolved === 1 ? '通过' : row.resolved === false || row.resolved === 0 ? '未通过' : '—',
      ])));
      section.append(wrap);
    } else section.append(element('p', '尚未收到逐题结果。'));
    section.append(element('h5', '执行与判题事件'));
    if (round.events_error) section.append(element('p', round.events_error, 'launch-error'));
    if (round.events.length) {
      const events = element('ul');
      for (const event of round.events) {
        const timestamp = event.created_at ?? event.ts;
        const date = new Date(typeof timestamp === 'number' ? timestamp * 1000 : timestamp);
        const detail = event.message ?? event.detail;
        const message = typeof detail === 'string' && detail ? detail : evalStatus(event.event_type ?? event.type ?? event.kind);
        events.append(element('li', Number.isNaN(date.valueOf()) ? message : `${date.toLocaleString('zh-CN')} · ${message}`));
      }
      section.append(events);
    } else if (!round.events_error) section.append(element('p', '平台尚未返回事件。'));
    return section;
  });
  byId('eval-job-rounds').replaceChildren(...sections);
}
