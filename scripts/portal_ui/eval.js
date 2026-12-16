function suiteTier(row) {
  if (row.slug === 'swe-bench-pro-21') return '主诊断集';
  return {diagnostic: '诊断集', holdout: '保留集', split: '待切分', excluded: '默认排除'}[row.tier];
}

function suiteLabel(row) {
  return [row.name || row.slug, suiteTier(row), row.task_count == null ? '' : row.task_count + ' 题']
    .filter(Boolean).join(' · ');
}

function suiteDisplay(text) {
  return text.replace('swe-bench-pro-v2-python#diag', 'Pro V2 Python · 诊断半份')
    .replace('swe-bench-pro-v2-python#holdout', 'Pro V2 Python · 保留半份');
}

// Use a fresh set of fields for each preview. Never remember consent across submissions.
function suiteGate(row, container, update) {
  container.replaceChildren();
  if (row.note) container.append(element('p', row.note, 'note'));
  if (row.tier !== 'holdout') return {ready: () => row.tier === 'diagnostic', value: () => undefined};
  const box = element('fieldset', undefined, 'experiment-scope');
  box.append(element('legend', '解锁保留集'), element('p', '只跑最终版本。看过平台判分后，这套题就不能再当作未见过的新题。'));
  function field(text, type) {
    const label = element('label', undefined, type === 'checkbox' ? 'experiment-check' : '');
    const input = element('input');
    input.type = type;
    input.autocomplete = 'off';
    if (type === 'checkbox') label.append(input, text);
    else label.append(element('span', text), input);
    box.append(label);
    return input;
  }
  const checked = field('我确认本次用于最终验收', 'checkbox');
  const slug = field('请键入题单名 ' + row.slug, 'text');
  const reason = field('解锁理由（不要填写地址、版本标签或凭据）', 'text');
  reason.maxLength = 500;
  let again;
  const previous = row.previous;
  if (previous) {
    box.append(element('p', '上次下发于 ' + new Date(previous.time).toLocaleString('zh-CN') +
      '，理由为「' + previous.reason + '」。ASES 提交号为 ' + previous.commit + '。', 'experiment-warning'));
    again = field('我已核对上次记录，确认再次下发', 'checkbox');
  }
  box.addEventListener('input', update);
  container.append(box);
  return {
    ready: () => checked.checked && slug.value === row.slug && !!reason.value.trim() && (!again || again.checked),
    value: () => ({checked: checked.checked, slug: slug.value, reason: reason.value.trim(),
      confirm_previous: again?.checked ? previous.id : undefined}),
  };
}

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
  let catalog, settings, retrySubmission, settingAction, gate;
  const gatePanel = element('div');
  start.parentNode.before(gatePanel);
  let loading = false, loadingSettings = false, submitting = false;
  const split = value => value.trim().split(/[,，\s]+/).filter(Boolean);
  const selection = () => fields.eval_set.value;
  const recall = () => { try { return JSON.parse(localStorage.getItem('ases-eval-last')) ?? {}; } catch { return {}; } };
  const remember = value => { try { localStorage.setItem('ases-eval-last', JSON.stringify(value)); } catch { /* private window */ } };
  const comparing = () => fields.goal.value === 'compare';
  const isAses = () => comparing() || fields.program.value === 'ases';
  const arms = mountEvalArms(byId('eval-arms'), () => updateHint());
  const selectedModel = () => fields.model_choice.value || fields.model.value.trim();

  function updateButtons() {
    const saving = settingAction === 'save';
    start.disabled = saving || loading || submitting || !catalog || !selection() || (!isAses() && !fields.version.value)
      || !gate?.ready() || !selectedModel() || taskCount() === 0 || (comparing() && !arms.ready());
    refreshCatalog.disabled = saving || loading;
    testConnection.disabled = Boolean(settingAction);
    saveConnection.disabled = Boolean(settingAction) || loading || submitting;
  }

  function taskCount() {
    if (fields.task_choice.value === manualTask) return split(fields.tasks.value).length;
    return fields.task_choice.value ? 1 : catalog?.suites.find(row => row.slug === selection())?.task_count ?? null;
  }

  function updateHint() {
    const hint = byId('eval-start-hint');
    const count = taskCount(), rounds = fields.repeats.valueAsNumber || 1;
    byId('eval-goal-help').textContent = comparing()
      ? '让各组用同一个模型做相同的题。可以只开关一项能力，观察它对通过率的影响。'
      : '每轮都让所选程序把题目做一遍。需要测试平台已有的 OpenCode 或 Claude Code 时，在下方选择程序版本。';
    if (count === 0) {
      hint.textContent = fields.task_choice.value === manualTask
        ? '请填写题目编号。多个编号用逗号或空格分开。' : '这套评测集里没有题目，请选择另一套。';
    } else if (comparing()) {
      const plans = arms.value().length;
      const total = count ? `，共做 ${number.format(plans * count * rounds)} 次` : '';
      hint.textContent = `${plans} 种方案 × ${count ?? '整套'} 题 × ${rounds} 轮${total}。`
        + (arms.problem() || (count && count < 6 ? '题目少于 6 道，适合检查流程。比较效果时建议增加题量。' : ''));
    } else {
      const total = count ? `${count} 题 × ${rounds} 轮，共 ${number.format(count * rounds)} 次作答。` : '';
      hint.textContent = total + (isAses() ? '每次新建任务都会打包并上传新版本。同一任务的多轮评测共用这份程序。'
        : '只运行选定的平台程序，成绩归该程序。');
    }
    updateButtons();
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
    if (!row || ['split', 'excluded'].includes(row.tier)) return;
    const whole = ['', row.task_count == null ? '整套题' : `整套题（${row.task_count} 题）`];
    const manual = [manualTask, '自己填题目编号…'];
    selectOptions(fields.task_choice, [whole, manual], manualTask);
    updateManualTasks();
    try {
      const {short_ids: ids} = await request('/api/eval/tasks?' + new URLSearchParams({suite}));
      // Keep what the user chose or typed while the list was loading.
      if (suite !== selection() || fields.task_choice.value !== manualTask || fields.tasks.value || !ids.length) return;
      const saved = recall();
      const initial = comparing() ? ''
        : [saved.suite === suite ? saved.task : undefined, firstTask, ids[0]].find(id => ids.includes(id));
      selectOptions(fields.task_choice, [whole, manual, ...ids.map(id => [id, id])], initial);
      updateManualTasks();
      updateHint();
    } catch { /* The task number can still be typed. */ }
  }

  function updateProgramsAndModels(keepSelection = false) {
    if (!catalog) return;
    const automatic = isAses();
    const engine = automatic ? 'opencode' : fields.agent_engine.value;
    byId('eval-engine-field').hidden = automatic;
    fields.agent_engine.disabled = automatic;
    byId('eval-program-field').hidden = automatic;
    byId('eval-arms').hidden = !comparing();
    byId('eval-program-choice').hidden = comparing();
    fields.variant.closest('label').hidden = comparing();
    start.textContent = comparing() ? '开始比较' : automatic ? '开始评测 ASES' : '开始评测';
    updateHint();
    const versions = catalog.versions.filter(row => {
      const name = typeof row.engine === 'string' ? row.engine.toLowerCase() : '';
      return !row.ases_package && (!name || (name === 'cc' ? 'claude-code' : name) === engine);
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
    arms.catalog(catalog);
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
    // A link from the experiment form may have opened settings while the request was in flight.
    const requested = !settings && connection.open;
    settings = saved;
    connection.hidden = false;
    connection.open = requested || !saved.configured;
    if (requested) connection.scrollIntoView({block: 'center'});
    settingsFields.base_url.value = saved.base_url;
    settingsFields.auth.value = saved.auth;
    settingsFields.ca_file.value = saved.ca_file;
    settingsFields.credential.value = '';
    const sources = {
      local: '当前使用本机保存的设置。',
      automatic: '已根据本机网络自动匹配平台。保存其他连接可覆盖自动匹配。',
      environment: '当前使用环境变量中的设置。环境变量优先于本机保存的设置。',
      startup: '当前使用启动门户时指定的设置。启动设置优先于本机保存的设置。',
    };
    const source = byId('eval-connection-source');
    source.textContent = sources[saved.source] ?? '';
    source.hidden = !source.textContent;
    byId('eval-connection-auth').open = saved.auth !== 'none' || Boolean(saved.ca_file);
    status.dataset.ok = 'false';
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
      selectOptions(fields.eval_set, suites.map(row => [row.slug, suiteLabel(row)]), selected);
      gate = suiteGate(suites.find(row => row.slug === selection()), gatePanel, updateButtons);
      if (!current) {
        clearTasks();
        loadTasks();
      }
      updateProgramsAndModels(keepSelection);
      form.hidden = false;
      status.dataset.ok = 'true';
      status.textContent = `已连接平台，共 ${suites.length} 套评测集。`;
      if (catalog.history_issue) status.textContent += ' 暂时读不到评测记录，仍可选择或手动填写模型。';
    } catch (error) {
      catalog = undefined;
      status.dataset.ok = 'false';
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
  for (const radio of fields.goal) radio.addEventListener('change', () => {
    if (comparing() && fields.task_choice.options.length > 2) fields.task_choice.value = '';
    updateManualTasks();
    updateProgramsAndModels(true);
  });
  for (const name of ['repeats', 'tasks']) fields[name].addEventListener('input', updateHint);
  for (const radio of fields.program) radio.addEventListener('change', () => {
    fields.variant.value = isAses() ? 'new' : 'baseline';
    updateProgramsAndModels();
  });
  fields.agent_engine.addEventListener('change', () => updateProgramsAndModels());
  fields.version.addEventListener('change', updateButtons);
  fields.model_choice.addEventListener('change', updateManualModel);
  fields.model.addEventListener('input', updateButtons);
  fields.eval_set.addEventListener('change', () => {
    clearTasks();
    gate = suiteGate(catalog.suites.find(row => row.slug === selection()), gatePanel, updateButtons);
    loadTasks();
    updateHint();
  });
  fields.task_choice.addEventListener('change', () => {
    updateManualTasks();
    updateHint();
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
        throw new Error('每题重复轮数须填写 1 到 10 的整数。');
      }
      const choice = fields.task_choice.value;
      const chosen = choice === manualTask ? split(fields.tasks.value) : choice ? [choice] : [];
      if (choice === manualTask && !chosen.length) throw new Error('请填写题目编号。');
      if (!isAses() && catalog.versions.some(row => row.label === fields.version.value && row.ases_package)) {
        throw new Error('所选版本是 ASES 程序包，请选择其他平台程序，或改为评测 ASES。');
      }
      const program = isAses() ? {program: 'ases', agent_engine: 'opencode'}
        : {version: fields.version.value, agent_engine: fields.agent_engine.value};
      const data = {...program, source: 'eval-platform', suite: selection(),
                    holdout: gate.value(),
                    model: selectedModel(), repeats: Array.from({length: rounds}, (_, index) => index + 1),
                    tasks: chosen, start_judge: fields.start_judge.checked};
      if (comparing()) data.arms = arms.value();
      else data.variant = fields.variant.value;
      if (fields.label.value.trim()) data.label = fields.label.value.trim();
      if (!data.tasks.length) {
        const suite = catalog.suites.find(row => row.slug === data.suite);
        const count = suite.task_count ?? (await request('/api/eval/tasks?' + new URLSearchParams({suite: data.suite}))).short_ids.length;
        const question = data.arms
          ? `确定要开始吗？${data.arms.length} 种方案各跑 ${count} 题、${rounds} 轮，共 ${data.arms.length * count * rounds} 次。`
          : `确定要跑整套吗？共 ${count} 题`;
        if (!window.confirm(question)) return;
      }
      const key = JSON.stringify(data);
      if (key !== retrySubmission?.key) {
        const bytes = crypto.getRandomValues(new Uint8Array(16));
        retrySubmission = {key, id: Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('')};
      }
      const {id} = await request('/api/batches', {...data, request_id: retrySubmission.id});
      retrySubmission = undefined;
      remember({suite: data.suite, task: chosen.length === 1 ? chosen[0] : undefined, model: data.model});
      choose(data.arms ? 'ablation' : 'eval', id, true);
      if (data.holdout) await loadCatalog();
    } catch (error) {
      if (error.status === 409) await loadCatalog();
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
