function mountEvalPlatform(request) {
  const panel = byId('launch-platform-eval');
  const form = byId('eval-platform-form');
  const fields = form.elements;
  const status = byId('eval-platform-status');
  const start = byId('eval-start');
  const refreshCatalog = byId('eval-load-catalog');
  const loadTasks = byId('eval-load-tasks');
  const refreshRuns = byId('eval-refresh-runs');
  const taskList = byId('eval-task-list');
  const runs = byId('eval-runs');
  const detail = byId('eval-run-detail');
  const statusLabels = {queued: '排队中', running: '运行中', judging: '判题中', agent_done: '执行结束',
                        done: '已完成', partial: '部分完成', failed: '失败', aborted: '已中止'};
  let catalog, runId, poll;
  let loading = false, submitting = false, refreshing = false;
  const split = value => value.trim().split(/[,，\s]+/).filter(Boolean);
  const state = value => statusLabels[value] ?? value ?? '—';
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
      updateVersions();
      status.textContent = `已读取 ${catalog.suites.length} 套平台评测集。`;
      await loadRuns();
    } catch (error) {
      status.textContent = launchErrorText(error);
    } finally {
      loading = refreshCatalog.disabled = false;
      updateButtons();
    }
  }

  function describeRun(run) {
    return [run.label || (validId(run.evaluation_id) ? `#${run.evaluation_id}` : '平台运行'),
      state(run.status), run.model, run.task_count == null || run.resolved_count == null ? null
        : `通过 ${run.resolved_count}/${run.task_count} 题`].filter(Boolean).join(' · ');
  }

  async function loadRuns() {
    if (refreshing) return;
    clearTimeout(poll);
    refreshing = refreshRuns.disabled = true;
    showLaunchError('eval-runs-error');
    try {
      const {runs: rows} = await request('/api/eval/runs');
      runs.replaceChildren();
      if (rows.length) {
        const list = element('ul');
        for (const run of rows) {
          const item = element('li');
          item.append(validId(run.evaluation_id)
            ? button(describeRun(run), () => showRun(run.evaluation_id)) : element('span', describeRun(run)));
          list.append(item);
        }
        runs.append(list);
      } else {
        runs.textContent = '平台暂无运行记录。';
      }
      if (!panel.hidden && rows.some(run => ['queued', 'running', 'judging'].includes(run.status))) {
        poll = setTimeout(loadRuns, 8000);
      }
    } catch (error) {
      showLaunchError('eval-runs-error', launchErrorText(error));
    } finally {
      refreshing = refreshRuns.disabled = false;
    }
  }

  async function showRun(id) {
    runId = id;
    detail.hidden = false;
    detail.textContent = `正在读取评测 #${id}。`;
    try {
      const {run} = await request(`/api/eval/runs/${id}`);
      if (runId !== id) return;
      detail.replaceChildren(element('h4', `评测 #${id}`), element('p', describeRun(run)));
      if (run.error) detail.append(element('p', run.error, 'launch-error'));
      const {attempts} = await request(`/api/eval/runs/${id}/attempts`);
      if (runId !== id) return;
      if (!attempts.length) {
        detail.append(element('p', '暂无逐题结果。'));
        return;
      }
      detail.append(batchTable(['题目', '状态', '通过'], attempts.map(row => [
        row.short_id ?? row.task_id ?? row.id ?? '—', state(row.status),
        row.resolved === true || row.resolved === 1 ? '通过' : row.resolved === false || row.resolved === 0 ? '未通过' : '—',
      ])));
    } catch (error) {
      if (runId === id) detail.append(element('p', launchErrorText(error), 'launch-error'));
    }
  }

  refreshCatalog.addEventListener('click', loadCatalog);
  refreshRuns.addEventListener('click', loadRuns);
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
    showLaunchError('eval-receipt');
    try {
      const rounds = split(fields.repeats.value);
      if (!rounds.length || rounds.some(value => !/^\d+$/.test(value) || !validId(Number(value)))) {
        throw new Error('轮次序号须为正整数，用逗号分隔，例如 1,2,3。');
      }
      const data = {agent_engine: fields.agent_engine.value, eval_set: selection(), version: fields.version.value,
                    model: fields.model.value.trim(), variant: fields.variant.value, repeats: rounds.map(Number),
                    tasks: split(fields.tasks.value), start_judge: fields.start_judge.checked};
      if (fields.label.value.trim()) data.label = fields.label.value.trim();
      const receipt = await request('/api/eval/runs', data);
      const id = receipt.evaluation_id ?? receipt.id;
      showLaunchError('eval-receipt', [id != null ? `平台已受理 #${id}` : '平台已受理', receipt.label,
        receipt.status ? state(receipt.status) : null].filter(Boolean).join(' · '));
      await loadRuns();
      if (validId(receipt.evaluation_id)) await showRun(receipt.evaluation_id);
    } catch (error) {
      showSubmitError(form, 'eval-submit-error', error);
    } finally {
      submitting = false;
      updateButtons();
    }
  });

  return visible => {
    panel.hidden = !visible;
    if (!visible) clearTimeout(poll);
    else if (!catalog) loadCatalog();
    else loadRuns();
  };
}
