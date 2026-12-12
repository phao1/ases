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
  function selectOptions(select, pairs, preferred) {
    const value = select.value;
    select.replaceChildren(...pairs.map(([id, name]) => new Option(name, id)));
    for (const candidate of [value, preferred]) {
      if (pairs.some(([id]) => candidate === id)) {
        select.value = candidate;
        break;
      }
    }
  }
  function updateChoices() {
    const formal = recipe.value === 'formal';
    focus.parentNode.hidden = recipe.value !== 'focus';
    el('analysis').hidden = formal;
    el('model-settings').hidden = !el('inferhub').checked;
    custom.parentNode.hidden = !!model.value;
    selectOptions(suite, data.suites.filter(row => data.acceptance.includes(row.slug) === formal)
      .map(row => [row.slug, (row.name || row.slug) + (row.task_count ? ' · ' + row.task_count + ' 题' : '')]),
      formal ? 'multi-swe-bench-java' : 'perf-acceptance');
  }
  function display(plan) {
    const card = element('div', undefined, 'experiment-scope');
    const title = element('div', undefined, 'experiment-heading');
    title.append(element('strong', plan.title),
      element('span', plan.formal ? '独立题集 · 仅报告结果' : '开发集 · 探索性结果', 'pill pill-run'));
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
    card.append(title, arms, label, list);
    if (chips.length > 6) {
      const rest = element('details'), more = element('div', undefined, 'chips');
      more.append(...chips.slice(6));
      rest.append(element('summary', '另 ' + (chips.length - 6) + ' 题'), more);
      card.append(rest);
    }
    const target = plan.comparisons[0];
    if (plan.key === 'smoke') {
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
    card.append(details);
    const desc = plan.capacity ? '网关标注上限 ' + number.format(plan.capacity) : plan.baseline_verified ?
      '窗口由操作者确认' : '网关未声明窗口，结果将标记为待核实';
    card.append(element('small', 'OpenCode ' + plan.opencode_version + ' · ' + desc));
    preview.replaceChildren(card);
    preview.hidden = false;
    capacity.parentNode.hidden = !!plan.capacity;
    el('capacity-label').textContent = '我已核实此模型支持 ' + number.format(plan.requested_window) + ' token';
    el('total').textContent = plan.tasks.length + ' 题 × ' + plan.arms.length + ' 组 × ' +
      plan.repeats.length + ' 轮，共 ' + number.format(plan.attempts) + ' 次作答';
    message(plan.blocked, true);
    start.disabled = !!plan.blocked;
  }
  async function prepare(gen) {
    const selection = {key: recipe.value, suite: suite.value, model: model.value || custom.value.trim(),
      focus: focus.value, confirmed_capacity: capacity.checked, inferhub: el('inferhub').checked && recipe.value !== 'formal',
      analysis_model: analyst.value.trim()};
    if (!selection.suite) return message('平台没有适用的题集，请切换方案或检查平台连接。', true);
    if (!selection.model) return message('网关未返回可用的模型清单，请填写平台上的模型 ID。');
    message('正在核对平台上的题单和模型…');
    try {
      const plan = await request(path + '/preview', selection);
      if (generation !== gen) return;
      display(plan);
      const bytes = crypto.getRandomValues(new Uint8Array(16));
      const request_id = Array.from(bytes, v => v.toString(16).padStart(2, '0')).join('');
      pending = {selection, digest: plan.digest, request_id};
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
      data = catalog;
      selectOptions(recipe, data.recipes.map(row => [row.key, row.title]), 'pilot');
      selectOptions(focus, data.focus.map(row => [row.id, row.title]), 'board');
      const entries = Object.entries(data.windows).sort((a, b) => (b[1] || 0) - (a[1] || 0));
      selectOptions(model, entries.map(([id, n]) => [id, id + (n ? ' · ' + number.format(n) : '')]));
      updateChoices();
      controls.disabled = false;
      await prepare(gen);
    } catch (error) {
      if (generation === gen) message(error.message, true);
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
