function mountLaunch() {
  byId('launch-placeholder').hidden = true;
  byId('launch-app').hidden = false;
  const form = byId('launch-form');
  const fields = form.elements;
  const confirm = byId('launch-confirm');
  const start = byId('launch-start-button');
  const estimateButton = byId('launch-estimate-button');
  const cancel = byId('launch-cancel');
  const message = byId('launch-error');
  const done = new Set(['completed', 'failed', 'cancelled', 'budget_exhausted']);
  let selected;
  let poll;
  let starting = false;
  let historyKey;
  let maxBudget;

  async function request(path, data) {
    const init = data === undefined ? {} : {
      method: 'POST', headers: {'Content-Type': 'application/json', 'X-ASES-Portal': '1'},
      body: JSON.stringify(data),
    };
    const response = await fetch(path, init);
    const body = await response.json();
    if (!response.ok) throw new Error(body.error || `请求失败（状态码 ${response.status}）`);
    return body;
  }

  function error(text = '') {
    message.textContent = text;
    message.hidden = !text;
  }

  function spec() {
    return {
      repo: fields.repo.value.trim(), ref: fields.ref.value.trim(), mode: fields.mode.value,
      prompt: fields.prompt.value, answer_format: fields.mode.value === 'qa' ? fields.answer_format.value : '',
      groups: [...fields.groups].filter(input => input.checked).map(input => input.value),
      small_window: fields.small_window.valueAsNumber, big_window: fields.big_window.valueAsNumber,
      test_command: fields.test_command.value, budget_usd: fields.budget_usd.valueAsNumber,
    };
  }

  function updateMode() {
    const qa = fields.mode.value === 'qa';
    const b0 = [...fields.groups].find(input => input.value === 'B0');
    b0.disabled = !qa;
    if (!qa) b0.checked = false;
    byId('launch-b0-hint').hidden = qa;
    byId('launch-answer-format').hidden = !qa;
    refreshTerms();
  }

  function updateWindows() {
    for (const label of form.querySelectorAll('[data-launch-window]')) {
      const value = fields[label.dataset.launchWindow + '_window'].valueAsNumber;
      label.textContent = Number.isFinite(value) && value > 0 ? windowPhrase(value) : '请填写窗口上限';
    }
    refreshTerms();
  }

  function updateConfirm() {
    const cap = fields.budget_usd.valueAsNumber;
    const shown = Number.isFinite(cap) ? `$${cap}` : '预算上限';
    byId('launch-confirm-label').textContent = `确认本任务最高支出 ${shown}`;
    start.disabled = starting || !confirm.checked || !fields.budget_usd.validity.valid;
  }

  async function showEstimate() {
    if (!fields.repo.reportValidity()) return;
    error();
    estimateButton.disabled = true;
    const output = byId('launch-estimate');
    output.textContent = '正在估算';
    try {
      const data = spec();
      delete data.test_command;
      const report = await request('/api/estimate?' + new URLSearchParams(data));
      const list = element('ul', undefined, 'launch-estimate-groups');
      for (const group of report.groups) {
        const fit = group.fits === false ? ' · 大窗口装不下整个仓库' : '';
        const item = element('li');
        item.append(namedLabel('groups', group.group), ` ${money(group.estimated_usd)}${fit}`);
        list.append(item);
      }
      output.replaceChildren(element('p', `仓库约 ${number.format(report.repo_tokens)} token，预计花费 ${money(report.estimated_usd)}`), list);
      refreshTerms();
    } catch (exc) {
      output.replaceChildren();
      error(exc.message);
    } finally {
      estimateButton.disabled = false;
    }
  }

  async function loadHistory() {
    const {jobs, max_usd: limit} = await request('/api/jobs');
    if (maxBudget === undefined) {
      fields.budget_usd.max = limit;
      if (fields.budget_usd.valueAsNumber > limit) fields.budget_usd.value = limit;
      maxBudget = limit;
      updateConfirm();
    }
    const key = JSON.stringify([jobs, selected]);
    if (key === historyKey) return;
    historyKey = key;
    const list = byId('launch-jobs');
    if (!jobs.length) {
      list.replaceChildren(quiet('暂无对比任务'));
      return;
    }
    list.replaceChildren(...jobs.map(job => {
      const item = button(undefined, () => choose(job.id), 'launch-history-item');
      item.setAttribute('aria-current', String(selected === job.id));
      const date = new Date(job.created_at * 1000).toLocaleString('zh-CN');
      item.append(element('strong', job.source), element('small', `${runStatus[job.status][1]} · ${date}`));
      return item;
    }));
    if (!selected) choose(jobs[0].id);
  }

  function choose(id) {
    clearTimeout(poll);
    selected = id;
    byId('launch-job').hidden = false;
    byId('launch-job-title').textContent = '对比任务';
    byId('launch-job-status').textContent = '正在读取任务';
    for (const name of ['launch-outcome', 'launch-cancel', 'launch-report-link']) byId(name).hidden = true;
    for (const name of ['launch-lanes', 'launch-trace', 'launch-cost']) byId(name).replaceChildren();
    refresh(id);
  }

  function draw(job, report) {
    const cap = job.spec.budget_usd;
    const cost = job.ledger.cost_usd;
    const meter = byId('launch-cost-meter');
    byId('launch-job-title').textContent = job.spec.source || '对比任务';
    byId('launch-job-status').textContent = runStatus[job.status][1];
    byId('launch-cost').textContent = `已花费 ${money(cost)} / $${cap} · ${number.format(job.ledger.calls)} 次调用`;
    meter.max = cap || 1;
    meter.value = Math.min(cost, cap);
    cancel.hidden = done.has(job.status) || job.status === 'cancelling';

    const meta = {small: job.spec.small_window, big: job.spec.big_window};
    const runs = report?.groups || job.lanes;
    byId('launch-lanes').replaceChildren(...runs.map(run => runCard(run, meta, {collapseAnswer: Boolean(report), liveChart: true})));
    byId('launch-trace').replaceChildren(traceView(runs.find(run => run.group === 'C')));
    const outcome = byId('launch-outcome');
    outcome.hidden = !report;
    if (report) {
      const link = byId('launch-report-link');
      link.href = job.report_md;
      link.hidden = false;
      outcome.replaceChildren(element('p', taskTakeaway({type: taskType(job.spec.mode)}, runs), 'case-takeaway'),
                              reportDetails(report));
    }
    refreshTerms();
  }

  async function refresh(id) {
    try {
      const job = await request(`/api/jobs/${id}`);
      if (id !== selected) return;
      const finished = done.has(job.status);
      const report = finished && job.report ? await request(job.report) : null;
      if (id !== selected) return;
      draw(job, report);
      if (!finished) poll = setTimeout(() => refresh(id), 1000);
      await loadHistory();
    } catch (exc) {
      if (id === selected) {
        error(exc.message);
        clearTimeout(poll);
        poll = setTimeout(() => refresh(id), 2000);
      }
    }
  }

  fields.mode.addEventListener('change', updateMode);
  for (const size of ['small_window', 'big_window']) fields[size].addEventListener('input', updateWindows);
  fields.budget_usd.addEventListener('input', () => { confirm.checked = false; updateConfirm(); });
  confirm.addEventListener('change', updateConfirm);
  estimateButton.addEventListener('click', showEstimate);
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (starting || !confirm.checked) return;
    error();
    starting = true;
    updateConfirm();
    try {
      const job = await request('/api/jobs', {...spec(), confirm_cost: true});
      confirm.checked = false;
      choose(job.id);
    } catch (exc) {
      error(exc.message);
    } finally {
      starting = false;
      updateConfirm();
    }
  });
  cancel.addEventListener('click', async () => {
    const id = selected;
    cancel.disabled = true;
    try {
      await request(`/api/jobs/${id}/cancel`, {});
      if (id === selected) {
        clearTimeout(poll);
        await refresh(id);
      }
    } catch (exc) {
      error(exc.message);
    } finally {
      cancel.disabled = false;
    }
  });
  updateMode();
  updateWindows();
  updateConfirm();
  loadHistory().catch(exc => error(exc.message));
}
