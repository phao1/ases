function mountEvalPlatform(request, choose) {
  const panel = byId('launch-platform-eval');
  const form = byId('eval-platform-form');
  const fields = form.elements;
  const status = byId('eval-platform-status');
  const start = byId('eval-start');
  const refreshCatalog = byId('eval-load-catalog');
  const loadTasks = byId('eval-load-tasks');
  const taskList = byId('eval-task-list');
  let catalog, retrySubmission;
  let loading = false, submitting = false;
  const split = value => value.trim().split(/[,，\s]+/).filter(Boolean);
  const validId = value => Number.isSafeInteger(value) && value > 0;
  const selection = () => fields.eval_set.value;

  function updateButtons() {
    start.disabled = loading || submitting || !catalog || !selection() || !fields.version.value;
    loadTasks.disabled = !selection() || loading;
  }

  function updateVersions() {
    const engine = fields.agent_engine.value;
    const versions = (catalog?.versions ?? []).filter(row => row.label &&
      (!row.engine || (row.engine === 'cc' ? 'claude-code' : row.engine) === engine));
    const previous = fields.version.value;
    selectOptions(fields.version, [['', '请选择版本'], ...versions.map(row =>
      [row.label, row.alias ? `${row.label} · ${row.alias}` : row.label])], previous);
    const hint = byId('eval-version-hint');
    hint.hidden = !catalog || versions.length > 0;
    hint.textContent = '平台暂无这个引擎的已登记版本。请先在平台的「被测版本」中登记。';
    updateButtons();
  }

  async function loadCatalog() {
    if (loading) return;
    loading = refreshCatalog.disabled = true;
    updateButtons();
    status.textContent = '正在读取平台评测集和被测版本。';
    try {
      catalog = await request('/api/eval/catalog');
      selectOptions(fields.eval_set, [['', '请选择评测集'], ...catalog.suites.filter(row => row.slug).map(row =>
        [row.slug, [row.name ?? row.slug, row.slug, row.task_count == null ? null : `${row.task_count} 题`]
          .filter((value, index, all) => value && all.indexOf(value) === index).join(' · ')])], selection());
      byId('eval-model-ids').replaceChildren(...(catalog.model_ids ?? []).map(id => {
        const item = element('option');
        item.value = id;
        return item;
      }));
      updateVersions();
      status.textContent = `已读取 ${catalog.suites.length} 套平台评测集。`;
    } catch (error) {
      status.textContent = launchErrorText(error);
    } finally {
      loading = refreshCatalog.disabled = false;
      updateButtons();
    }
  }

  refreshCatalog.addEventListener('click', loadCatalog);
  fields.agent_engine.addEventListener('change', updateVersions);
  fields.version.addEventListener('change', updateButtons);
  fields.eval_set.addEventListener('change', () => {
    fields.tasks.value = '';
    taskList.replaceChildren();
    taskList.hidden = true;
    updateButtons();
  });
  loadTasks.addEventListener('click', async () => {
    const suite = selection();
    taskList.hidden = false;
    taskList.textContent = '正在读取题目编号。';
    try {
      const {short_ids: ids} = await request('/api/eval/tasks?' + new URLSearchParams({suite}));
      if (suite !== selection()) return;
      if (!ids.length) {
        taskList.textContent = '平台未返回 short_id。可手动填写或留空跑整套。';
        return;
      }
      const label = element('label', `从 ${ids.length} 个题目编号中选择`);
      const select = element('select');
      selectOptions(select, [['', '请选择题目编号'], ...ids.map(id => [id, id])], '');
      select.addEventListener('change', () => {
        if (select.value) fields.tasks.value = [...new Set([...split(fields.tasks.value), select.value])].join(',');
        select.value = '';
      });
      label.append(select);
      taskList.replaceChildren(label);
    } catch (error) {
      if (suite === selection()) taskList.textContent = launchErrorText(error);
    }
  });

  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (start.disabled) return;
    submitting = true;
    updateButtons();
    showLaunchError('eval-submit-error');
    try {
      const rounds = split(fields.repeats.value);
      if (!rounds.length || rounds.some(value => !/^\d+$/.test(value) || !validId(Number(value)))) {
        throw new Error('轮次序号须为正整数，用逗号分隔，例如 1,2,3。');
      }
      const data = {agent_engine: fields.agent_engine.value, source: 'eval-platform', suite: selection(), version: fields.version.value,
                    model: fields.model.value.trim(), variant: fields.variant.value, repeats: rounds.map(Number),
                    tasks: split(fields.tasks.value), start_judge: fields.start_judge.checked};
      if (fields.label.value.trim()) data.label = fields.label.value.trim();
      const key = JSON.stringify(data);
      if (key !== retrySubmission?.key) {
        const bytes = crypto.getRandomValues(new Uint8Array(16));
        retrySubmission = {key, id: Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('')};
      }
      const {id} = await request('/api/batches', {...data, request_id: retrySubmission.id});
      retrySubmission = undefined;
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
    if (visible && !catalog) loadCatalog();
  };
}

function evalStatus(value) {
  const labels = {queued: '排队中', confirming: '核对派发回执', collecting: '收取逐题结果中', running: '运行中', judging: '判题中',
    agent_done: '引擎执行结束', done: '已完成', partial: '部分完成', failed: '失败', aborted: '已中止'};
  return labels[value] ?? value ?? '—';
}

function drawEvalTask(job) {
  byId('eval-job-title').textContent = job.title;
  byId('eval-job-status').textContent = [
    evalStatus(job.status), job.spec.eval_set, job.spec.agent_engine, job.spec.version, job.spec.model,
  ].join(' · ');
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
        row.short_id ?? row.task_id ?? row.id ?? '—', evalStatus(row.status),
        row.resolved === true || row.resolved === 1 ? '通过' : row.resolved === false || row.resolved === 0 ? '未通过' : '—',
      ])));
      section.append(wrap);
    } else section.append(element('p', '尚未收到逐题结果。'));
    section.append(element('h5', '执行与判题事件'));
    if (round.events_error) section.append(element('p', round.events_error, 'launch-error'));
    if (round.events.length) {
      const events = element('ul');
      for (const event of round.events) {
        const message = [event.created_at ?? event.ts, event.event_type ?? event.type ?? event.kind,
          event.message ?? event.detail].filter(value => typeof value === 'string' || typeof value === 'number');
        events.append(element('li', message.join(' · ') || JSON.stringify(event)));
      }
      section.append(events);
    } else if (!round.events_error) section.append(element('p', '平台尚未返回事件。'));
    return section;
  });
  byId('eval-job-rounds').replaceChildren(...sections);
}
