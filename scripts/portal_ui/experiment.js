// Preview and launch use the same frozen plan. Only the server determines capabilities and task IDs.
function mountExperiments(request, choose) {
  const el = key => byId('experiment-' + key);
  const root = el('builder'), recipe = el('recipe'), suite = el('suite'), model = el('model');
  const custom = el('custom'), focus = el('focus'), capacity = el('capacity'), analyst = el('analyst');
  const preview = el('preview'), start = el('start'), controls = el('controls');
  const path = '/api/eval/experiments';
  let data, generation = 0, pending, busy = false, timer;
  for (const metric of snapshot.content.design.metrics) {
    el('targets').append(element('dt', metric.title), element('dd', metric.pass));
  }

  function message(text, error = false) {
    el('status').textContent = text;
    el('status').className = error ? 'launch-error' : '';
    el('status').hidden = !text;
  }
  function invalidate() {
    clearTimeout(timer);
    pending = null;
    start.disabled = preview.hidden = true;
    el('total').textContent = '';
    return ++generation;
  }
  function selectOptions(select, pairs, preferred, reset = false) {
    const value = reset ? null : select.value;
    select.replaceChildren(...pairs.map(([id, name]) => new Option(name, id)));
    for (const candidate of [value, preferred]) {
      if (pairs.some(([id]) => candidate === id)) {
        select.value = candidate;
        break;
      }
    }
  }
  function updateChoices(reset = false) {
    const formal = recipe.value === 'formal';
    focus.parentNode.hidden = recipe.value !== 'focus';
    el('analysis').hidden = formal;
    el('model-settings').hidden = !el('inferhub').checked;
    custom.parentNode.hidden = !!model.value;
    const suites = data.suites.filter(row => data.acceptance.includes(row.slug) === formal)
      .map(row => [row.slug, (row.name || row.slug) + (row.task_count ? ' · ' + row.task_count + ' 题' : '')]);
    if (!formal && !suites.some(([id]) => id === data.defaults.suite)) suites.unshift(['', '首轮题集暂不可用']);
    selectOptions(suite, suites, formal ? 'multi-swe-bench-java' : data.defaults.suite, reset);
  }
  function display(plan) {
    el('title').textContent = plan.title;
    const quick = plan.key === 'quick';
    const card = element('div', undefined, 'experiment-scope');
    const title = element('div', undefined, 'experiment-heading');
    const suiteName = data.suites.find(entry => entry.slug === plan.eval_set)?.name;
    title.append(element('strong', suiteName || plan.eval_set),
      element('span', quick ? '目标 10 分钟内' : plan.formal ? '独立题集 · 仅报告结果' : '开发集 · 探索性结果', 'pill pill-run'));
    const arms = element('div', undefined, 'experiment-arms');
    for (const arm of plan.arms) {
      const item = element('div');
      item.append(element('strong', arm.name), element('small', arm.opencode === 'native' ?
        '原生独立解题' : '只读探索 + ASES · ' + arm.abilities.length + ' 项'));
      arms.append(item);
    }
    const label = element('p', plan.eval_set + ' · ' + plan.tasks.length + ' 题', 'experiment-suite');
    const list = element('div', undefined, 'chips');
    const chips = plan.tasks.map(task => element('code', task, 'chip'));
    list.append(...chips.slice(0, 6));
    const modelLine = element('p', (quick ? '模型 · ' : '共用模型 · ') + plan.model, 'experiment-model-line');
    if (data.model_source === 'history') modelLine.append('（沿用近期 OpenCode 记录）');
    card.append(title, modelLine, arms, label, list);
    if (chips.length > 6) {
      const rest = element('details'), more = element('div', undefined, 'chips');
      more.append(...chips.slice(6));
      rest.append(element('summary', '另 ' + (chips.length - 6) + ' 题'), more);
      card.append(rest);
    }
    const target = plan.comparisons[0];
    if (quick) {
      card.append(element('p', '只跑一次 ASES，检查上传、做题、补丁、判题和反馈。不会自动启动对照组。'),
        element('p', '作答限时 ' + plan.arms[0].time_limit_s / 60 + ' 分钟。排队和判题可能使总用时超过 10 分钟。执行器明确回退时将请求停止本次联调。', 'note'));
    } else if (plan.key === 'smoke') {
      card.append(element('p', '核对两组的模型、补丁、判题、用量与窗口记录。单题不作效果判断。'));
    } else if (plan.key === 'ablation' || plan.key === 'focus') {
      card.append(element('p', '固定 200K。相邻两组只改变一项能力，估算它在已有能力上的增益。'));
      card.append(element('p', '优先复测有实际调用、净多解至少 1 题的能力。零触发时先补适用题。'));
    } else {
      card.append(element('p', target.name + '取 ASES 通过率减去 1M 对照组通过率。' + target.goal));
    }
    const details = element('details'), tests = element('ul');
    for (const row of plan.comparisons) {
      const line = element('li');
      line.append(element('strong', plan.arms[row.left].name + ' − ' + plan.arms[row.right].name + '  '),
        document.createTextNode(row.goal));
      tests.append(line);
    }
    details.append(element('summary', '查看 ' + plan.comparisons.length + ' 项对比与预期'), tests);
    if (plan.comparisons.length) card.append(details);
    const desc = plan.capacity ? '网关标注上限 ' + number.format(plan.capacity) : plan.baseline_verified ?
      '窗口由操作者确认' : '网关未声明窗口，结果将标记为待核实';
    const review = plan.formal ? '只汇总成绩' : plan.inferhub ? 'InferHub 自动分析，离线时用本机规则' : '本机规则分析';
    card.append(element('small', 'OpenCode ' + plan.opencode_version + ' · ' + desc + ' · 自动判题 · ' + review));
    preview.replaceChildren(card);
    preview.hidden = false;
    capacity.parentNode.hidden = !!plan.capacity;
    el('capacity-label').textContent = '我已核实此模型支持 ' + number.format(plan.requested_window) + ' token';
    el('total').textContent = plan.tasks.length + ' 题 × ' + plan.arms.length + ' 组 × ' +
      plan.repeats.length + ' 轮，共 ' + number.format(plan.attempts) + ' 次作答';
    message(plan.blocked, true);
    if (plan.blocked) el('adjust').open = true;
    start.disabled = !!plan.blocked;
  }
  async function prepare(gen, initial = false) {
    const selection = {key: recipe.value, suite: suite.value, model: model.value || custom.value.trim(),
      focus: focus.value, confirmed_capacity: capacity.checked, inferhub: el('inferhub').checked && recipe.value !== 'formal',
      analysis_model: analyst.value.trim()};
    if (initial && data.issue) return message(data.issue, true);
    if (!selection.suite) return message('平台没有适用的题集，请刷新平台资源。', true);
    if (!selection.model) return message('暂时无法匹配共用模型，请刷新平台资源。', true);
    message('正在核对平台上的题单和模型…');
    try {
      const same = initial && data.default_plan && Object.entries(data.defaults).every(([key, value]) => selection[key] === value);
      const plan = same ? data.default_plan : await request(path + '/preview', selection);
      if (generation !== gen) return;
      const bytes = crypto.getRandomValues(new Uint8Array(16));
      const request_id = Array.from(bytes, v => v.toString(16).padStart(2, '0')).join('');
      pending = {selection, digest: plan.digest, request_id};
      display(plan);
    } catch (error) {
      if (generation === gen) message(error.message, true);
    }
  }
  async function load() {
    if (busy) return;
    const gen = invalidate();
    controls.disabled = true;
    capacity.checked = false;
    capacity.parentNode.hidden = true;
    message('正在读取公司评测平台资源…');
    try {
      const catalog = await request(path);
      if (gen !== generation) return;
      const initial = !data;
      data = catalog;
      const defaults = data.defaults;
      if (initial) {
        el('inferhub').checked = defaults.inferhub;
        analyst.value = defaults.analysis_model;
        custom.value = '';
      }
      selectOptions(recipe, data.recipes.map(row => [row.key, row.title]), defaults.key, initial);
      selectOptions(focus, data.focus.map(row => [row.id, row.title]), defaults.focus, initial);
      const entries = Object.entries(data.windows).sort((a, b) => (b[1] || 0) - (a[1] || 0));
      const choices = entries.map(([id, n]) => [id, id + (n ? ' · ' + number.format(n) : '')]);
      if (!defaults.model) choices.unshift(['', '未匹配到可用模型']);
      selectOptions(model, choices, defaults.model, initial);
      updateChoices(initial);
      controls.disabled = false;
      await prepare(gen, initial);
    } catch (error) {
      if (generation === gen) message(error.status === 503 ?
        '暂未识别到评测平台。请连接公司网络后重新打开门户，或通过「平台连接」查看设置。' : error.message, true);
    }
  }
  controls.addEventListener('input', event => {
    if (busy || !data) return;
    if ([recipe, model, custom].includes(event.target)) capacity.checked = false;
    if (event.target === recipe || event.target === model || event.target === el('inferhub')) updateChoices();
    const gen = invalidate();
    timer = setTimeout(() => prepare(gen), event.target.type === 'text' ? 400 : 0);
  });
  el('reload').addEventListener('click', load);
  el('settings').addEventListener('click', () => {
    document.querySelector('[name="suite-source"][value="eval-platform"]').click();
    byId('eval-connection').open = true;
    byId('eval-connection').scrollIntoView({block: 'center'});
  });
  start.addEventListener('click', async () => {
    if (!pending || busy || start.disabled) return;
    const submission = pending;
    busy = start.disabled = controls.disabled = el('reload').disabled = el('settings').disabled = true;
    message('正在校验题单并打包各组程序。提交后可在任务历史中继续跟踪。');
    try {
      const job = await request(path, submission);
      pending = null;
      message('已提交，请在历史任务中查看结果。');
      choose('ablation', job.id, true);
      if (!root.hidden) {
        busy = false;
        load();
      }
    } catch (error) {
      message(error.message, true);
      if (error.status === 409) pending = null;
      start.disabled = !pending;
    } finally {
      busy = controls.disabled = el('reload').disabled = el('settings').disabled = false;
    }
  });
  return active => {
    root.hidden = !active;
    if (active) load();
    else if (!busy) invalidate();
  };
}
