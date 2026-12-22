// Preview and launch use the same frozen plan. Only the server determines capabilities and task IDs.
function mountExperiments(request, choose) {
  const el = key => byId('experiment-' + key);
  const root = el('builder'), recipe = el('recipe'), suite = el('suite'), model = el('model');
  const custom = el('custom'), focus = el('focus'), capacity = el('capacity'), analyst = el('analyst');
  const preview = el('preview'), start = el('start'), controls = el('controls');
  const path = '/api/eval/experiments';
  // The server's short names remain searchable in existing task records and guides.
  const recipes = {
    paired5: ['用最多 5 道题比较两组', '先让 ASES 200K 和原生 OpenCode 1M 各做一轮，检查判题、补丁和执行记录。'],
    paired: ['用整套开发题比较两组', '让 ASES 200K 和原生 OpenCode 1M 各做一轮。只比较同题同轮、两组执行都已核实的作答。'],
    quick: ['用 1 道题检查流程', '只让 ASES 作答一次。即使答错，也能检查代码改动、自动判题和反馈是否正常。'],
    pilot: ['用最多 6 道题比较三组', '同一批题交给 ASES 和两个窗口大小不同的 OpenCode。先找出哪些题的结果不同。'],
    smoke: ['用 1 道题比较两组', '用同一模型比较 ASES 200K 和原生 OpenCode 1M 的判题结果、Token 消耗和耗时。'],
    ablation: ['逐项开启能力', '从基础工具开始，每组多开一项，比较相邻两组。'],
    'ablation-knockout': ['逐项关闭能力', '从八项全开开始，每组选一项关闭，依赖它的能力也一起关闭。组名列出实际关闭的能力。'],
    focus: ['验证一项能力', '用同一批题做三轮。两组只相差选中的一项能力，查看差异能否重复出现。'],
    repeat: ['用整套开发题复测', '让三组各做三轮，检查之前发现的差异是否稳定。开发题用于改进方案。'],
    formal: ['用独立题集验收', '让 ASES 和大窗口 OpenCode 各做三轮。只汇总成绩，保留这套题用于独立验收。'],
  };
  let data, generation = 0, pending, busy = false, timer, gate;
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
    start.removeAttribute('data-request-id');
    start.removeAttribute('data-plan-digest');
    start.disabled = preview.hidden = true;
    el('total').textContent = '';
    el('dispatch').hidden = true;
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
    const paired = ['paired5', 'paired'].includes(recipe.value);
    if (paired) el('batch').checked = true;
    el('batch').disabled = paired;
    el('retries').hidden = !el('batch').checked;
    el('purpose').textContent = recipes[recipe.value]?.[1] ?? '';
    el('title').textContent = recipes[recipe.value]?.[0] ?? recipe.selectedOptions[0]?.textContent;
    focus.parentNode.hidden = recipe.value !== 'focus';
    el('analysis').hidden = formal;
    el('model-settings').hidden = !el('inferhub').checked;
    custom.parentNode.hidden = !!model.value;
    const preferred = data.recipes.find(row => row.key === recipe.value).suite;
    const suites = data.suites.filter(row => row.tier === (formal ? 'holdout' : 'diagnostic'))
      .map(row => [row.slug, suiteLabel(row)]);
    if (!suites.some(([id]) => id === preferred)) suites.unshift(['', '默认题集暂不可用，请另选']);
    selectOptions(suite, suites, preferred, reset);
  }
  function display(plan) {
    el('title').textContent = recipes[plan.key]?.[0] ?? plan.title;
    const quick = plan.key === 'quick';
    const card = element('div', undefined, 'experiment-scope');
    const title = element('div', undefined, 'experiment-heading');
    const selected = data.suites.find(entry => entry.slug === plan.eval_set);
    title.append(element('strong', selected.name || plan.eval_set), element('span', suiteTier(selected), 'pill pill-run'));
    const arms = element('div', undefined, 'experiment-arms');
    for (const arm of plan.arms) {
      const item = element('div');
      item.append(element('strong', arm.name), element('small', arm.opencode === 'native' ?
        'OpenCode 独立查找、修改和测试代码' : 'OpenCode 先查找线索，ASES 再修改和测试代码。已启用 ' + arm.abilities.length + ' 项能力。'));
      arms.append(item);
    }
    const label = element('p', '题目编号', 'experiment-suite');
    const list = element('div', undefined, 'chips');
    const chips = plan.tasks.map(task => element('code', task, 'chip'));
    list.append(...chips.slice(0, 6));
    const modelLine = element('p', (quick ? '答题模型　' : '各组共用模型　') + plan.model, 'experiment-model-line');
    if (data.model_source === 'history') modelLine.append('（沿用近期 OpenCode 记录）');
    card.append(title, modelLine, arms, label, list);
    if (chips.length > 6) {
      const rest = element('details'), more = element('div', undefined, 'chips');
      more.append(...chips.slice(6));
      rest.append(element('summary', '另 ' + (chips.length - 6) + ' 题'), more);
      card.append(rest);
    }
    card.append(element('p', '窗口是模型一次能处理的输入和输出总量。200K 表示 20 万个 token（文本长度单位），1M 表示 100 万个。', 'note'));
    if (plan.key === 'smoke') {
      card.append(element('p', '两组各提交一次，平台可以并行调度。ASES 探查后，若有多个区域且预算充足，最多 5 个专家会同时分析，每个专家独立使用最多 200K。主控汇总线索、修改并测试。全部调用都计入总量。', 'note'));
      if (!plan.baseline_verified) {
        card.append(element('p', '网关未公布窗口上限。请核实所选模型支持 1M，否则对照结果会标为待核实。', 'experiment-warning'));
      }
    }
    if (quick) {
      card.append(element('p', '作答限时 ' + plan.arms[0].time_limit_s / 60 + ' 分钟。加上排队和判题，总用时可能超过 10 分钟。', 'note'));
    }
    const details = element('details'), tests = element('ul');
    for (const row of plan.comparisons) {
      const line = element('li');
      line.append(element('strong', plan.arms[row.left].name + ' − ' + plan.arms[row.right].name + '  '),
        document.createTextNode(row.goal));
      tests.append(line);
    }
    details.append(element('summary', '查看 ' + plan.comparisons.length + ' 项对比与预期'), tests);
    if (plan.comparisons.length && plan.key !== 'smoke') card.append(details);
    const desc = plan.capacity ? '模型上限 ' + tokenSize(plan.capacity) + ' token' : plan.baseline_verified ?
      '已手动确认窗口上限' : '未获取模型窗口上限，结果待核实';
    const review = plan.formal ? '只汇总成绩' : plan.inferhub ? 'InferHub 自动分析，离线时用本机规则' : '本机规则分析';
    const more = element('details');
    more.append(element('summary', '查看程序版本和运行规则'),
      element('p', 'OpenCode ' + plan.opencode_version + ' · ' + desc + ' · 自动判题 · ' + review));
    if (quick) more.append(element('p', '如果平台明确改用了本地程序，门户会请求停止这次试跑，结果不计入 ASES 成绩。'));
    if (data.auto_repair) card.append(element('p', plan.key === 'smoke' ?
      '已开启控制机自动补包。两组程序都通过执行侧下载校验后才会提交。' :
      '已开启控制机自动补包。每份程序通过执行侧下载校验后才会提交。', 'note'));
    card.append(more);
    const confirmation = element('div');
    preview.replaceChildren(confirmation, card);
    gate = suiteGate(selected, confirmation, () => {
      start.disabled = busy || !pending || !!plan.blocked || !gate.ready();
    });
    preview.hidden = false;
    capacity.parentNode.hidden = !!plan.capacity;
    el('capacity-label').textContent = '我已核实此模型支持 ' + number.format(plan.requested_window) + ' token';
    el('total').textContent = plan.tasks.length + ' 题 × ' + plan.arms.length + ' 组 × ' +
      plan.repeats.length + ' 轮，共 ' + number.format(plan.attempts) + ' 次作答';
    start.textContent = plan.batch ? '启动批量任务' : '启动任务';
    el('dispatch').textContent = plan.batch ?
      '每组打包一次，缺包时最多重试 ' + plan.max_retries + ' 次。可以关闭浏览器，请保留门户进程。重启门户会继续未完成的作答。' :
      '点击「启动任务」会为每组打包并上传新版本。即使代码没变，文件的 SHA-256 也会更新。补传或按原版本提交时沿用原文件。';
    el('dispatch').hidden = Boolean(plan.blocked);
    message(plan.blocked, true);
    if (plan.blocked) el('adjust').open = true;
    start.disabled = !!plan.blocked || !gate.ready();
  }
  async function prepare(gen, initial = false) {
    const selection = {key: recipe.value, suite: suite.value, model: model.value || custom.value.trim(),
      focus: focus.value, confirmed_capacity: capacity.checked, inferhub: el('inferhub').checked && recipe.value !== 'formal',
      analysis_model: analyst.value.trim()};
    if (el('batch').checked) {
      selection.batch = true;
      selection.max_retries = el('max-retries').valueAsNumber;
      if (!Number.isSafeInteger(selection.max_retries) || selection.max_retries < 0)
        return message('重试次数请填写零或正整数。', true);
    }
    if (initial && data.issue) {
      el('adjust').open = true;
      return message(data.issue, true);
    }
    if (!selection.suite) return message('平台没有适用的题集，请点「刷新题目和模型」。', true);
    if (!selection.model) return message('暂时无法匹配共用模型，请点「刷新题目和模型」。', true);
    message('正在核对平台上的题单和模型…');
    try {
      const same = initial && data.default_plan && Object.entries(data.defaults).every(([key, value]) => selection[key] === value);
      const plan = same ? data.default_plan : await request(path + '/preview', selection);
      if (generation !== gen) return;
      const bytes = crypto.getRandomValues(new Uint8Array(16));
      const request_id = Array.from(bytes, v => v.toString(16).padStart(2, '0')).join('');
      pending = {selection, digest: plan.digest, request_id};
      // The server uses this ID for the job too. Record it before clicking, even if the POST response is lost.
      start.setAttribute('data-request-id', request_id);
      start.setAttribute('data-plan-digest', plan.digest);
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
    message('正在读取公司平台的题目和模型…');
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
      selectOptions(recipe, data.recipes.map(row => {
        const title = recipes[row.key] ? recipes[row.key][0] + '（' + row.title + '）' : row.title;
        const count = row.attempts == null ? '待核对题数' : number.format(row.attempts) + ' 次作答';
        return [row.key, [title, row.suite, suiteTier({...row, slug: row.suite}), count].join(' · ')];
      }), defaults.key, initial);
      selectOptions(focus, data.focus.map(row => [row.id, row.title]), defaults.focus, initial);
      const entries = Object.entries(data.windows).sort((a, b) => (b[1] || 0) - (a[1] || 0));
      const choices = entries.map(([id, n]) => [id, id + (n ? ' · 最多 ' + tokenSize(n) + ' token' : '')]);
      if (!defaults.model) choices.unshift(['', '未匹配到可用模型']);
      selectOptions(model, choices, defaults.model, initial);
      updateChoices(initial);
      el('adjust').hidden = false;
      controls.disabled = false;
      await prepare(gen, initial);
    } catch (error) {
      if (generation === gen) message(error.status === 503 ?
        '尚未连接公司评测平台。请先连接公司网络，再点「设置平台连接」。也可以选择「本机评测集」。' : error.message, true);
    }
  }
  controls.addEventListener('input', event => {
    if (busy || !data) return;
    if ([recipe, model, custom].includes(event.target)) capacity.checked = false;
    if (event.target === recipe || event.target === model || event.target === el('inferhub') || event.target === el('batch'))
      updateChoices(event.target === recipe);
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
    if (!pending || busy || start.disabled || !gate.ready()) return;
    const submission = {...pending, holdout: gate.value()};
    busy = start.disabled = controls.disabled = el('reload').disabled = el('settings').disabled = true;
    message('正在校验题单并打包各组程序。提交后可在任务历史中继续跟踪。');
    try {
      const job = await request(path, submission);
      pending = null;
      message('已提交，请在任务历史中查看结果。');
      choose('ablation', job.id, true);
      if (!root.hidden) {
        busy = false;
        load();
      }
    } catch (error) {
      message(error.message, true);
      if (error.status === 409) pending = null;
      start.disabled = !pending || !gate.ready();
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
