// A task on the company platform: one program over some rounds, or a comparison of several plans.
function evalStatus(value) {
  const labels = {uploading: '打包上传中', queued: '排队中', confirming: '核对平台是否收到任务', collecting: '等待逐题结果',
    running: '做题中', judging: '判题中', agent_done: '已做完，没有判题', done: '已完成', partial: '部分完成',
    failed: '失败', aborted: '已停止', error: '出错'};
  return labels[value] ?? value ?? '—';
}

function evalTone(value) {
  return {done: 'good', agent_done: 'good', partial: 'warn', failed: 'bad', error: 'bad', aborted: 'idle', queued: 'idle'}[value] ?? 'run';
}

// What happened to one attempt at one task.
function evalOutcome(row) {
  if ((row.resolved === true || row.resolved === 1) && !['failed', 'error', 'aborted'].includes(row.status)) {
    const warning = evalExitNote(row);
    return {tone: 'good', mark: '✓', text: warning ? '通过 · ' + warning : '通过'};
  }
  if (row.resolved === false || row.resolved === 0) return {tone: 'bad', mark: '✗', text: '没通过'};
  if (row.status === 'failed') return {tone: 'bad', mark: '✗', text: '没做成'};
  if (row.status === 'error') return {tone: 'warn', mark: '!', text: '运行出错'};
  if (row.status === 'aborted') return {tone: 'idle', mark: '–', text: '已停止'};
  return {tone: evalTone(row.status) === 'good' ? 'idle' : evalTone(row.status), mark: '…', text: evalStatus(row.status)};
}

function evalExitNote(row) {
  const code = Number.isInteger(row?.agent_exit) && row.agent_exit !== 0 ? '退出码 ' + row.agent_exit : '';
  if (!row?.execution_failed && !code) return '';
  const reason = row?.step_limit ? '主控步数耗尽' : row?.platform_timeout ? '平台标记超时' :
    row?.sigterm ? '收到 SIGTERM' : row?.startup_code ? '启动失败' : '程序异常结束';
  return [reason, code].filter(Boolean).join(' · ');
}

const evalTaskName = row => String(row.task?.short_id || row.short_id || row.task_short_id || row.task?.name || row.task?.id || row.task_id || row.id || '—');
const evalEngine = value => ({opencode: 'OpenCode', 'claude-code': 'Claude Code'})[value] ?? value;
const evalPercent = value => value == null ? '—' : `${Math.round(value * 100)}%`;
const evalCount = value => value == null ? '—' : value >= 1000000 ? `${decimals(value / 1000000, 1)}M`
  : value >= 10000 ? `${Math.round(value / 1000)}K` : number.format(Math.round(value));

function evalDuration(seconds) {
  if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return '—';
  if (seconds < 60) return `${Math.round(seconds)} 秒`;
  const minutes = Math.round(seconds / 60);
  return minutes < 60 ? `${minutes} 分钟` : `${Math.floor(minutes / 60)} 小时 ${minutes % 60} 分`;
}

function evalPill(tone, text, tag = 'span') {
  const node = element(tag, text, `pill pill-${tone}`);
  if (tag === 'button') node.type = 'button';
  return node;
}

function evalTiles(tiles) {
  byId('eval-job-tiles').replaceChildren(...tiles.filter(Boolean).map(([label, value, note]) => {
    const tile = element('div', undefined, 'eval-tile');
    tile.append(element('span', label), element('strong', value), element('small', note ?? ''));
    return tile;
  }));
}

function evalTable(headings, className) {
  const wrap = element('div', undefined, 'table-scroll');
  const table = element('table', undefined, className);
  const head = element('tr');
  for (const heading of headings) {
    const cell = element('th');
    cell.scope = 'col';
    cell.append(heading);
    head.append(cell);
  }
  const thead = element('thead'), body = element('tbody');
  thead.append(head);
  table.append(thead, body);
  wrap.append(table);
  return {wrap, body};
}

function evalRow(body, heading, cells) {
  const row = element('tr');
  const first = element('th');
  first.scope = 'row';
  first.append(...[heading].flat());
  row.append(first, ...cells.map(content => {
    const cell = element('td');
    cell.append(...[content].flat());
    return cell;
  }));
  body.append(row);
}

function evalSection(title, note, ...content) {
  const section = element('section', undefined, 'card eval-section');
  section.append(element('h4', title));
  if (note) section.append(element('p', note, 'note'));
  section.append(...content);
  return section;
}

function executionStats(ases, failed = false) {
  if (!ases) return '';
  const roles = {scout: '只读探查', native: '独立解题'};
  const states = {succeeded: '成功', failed: '失败', running: '进行中', pending: '尚未开始'};
  const calls = ases.calls ?? {};
  const entries = [
    ases.simulated && '模拟数据', ases.opencode && 'OpenCode ' + (ases.opencode_version ?? '') +
      ' ' + roles[ases.opencode] + ' · ' + (states[ases.opencode_status] ?? '未报告状态'),
    ases.opencode_steps != null && ases.opencode_steps + ' 步',
    ases.scout_timeout_s && '探查超时（' + ases.scout_timeout_s + ' 秒）',
    ases.scout_handoff === 'rounds' && '按搜索轮数收尾',
    ases.scout_handoff === 'time' && '按探查用时收尾',
    calls.opencode != null && 'OpenCode 调用 ' + calls.opencode + ' 次',
    calls.main != null && 'ASES 主控调用 ' + calls.main + ' 次',
    ases.requested_window && '计划窗口 ' + number.format(ases.requested_window),
    ases.window && '生效窗口 ' + number.format(ases.window),
    ases.max_delivered_tokens != null && '单次最多 ' + number.format(ases.max_delivered_tokens) + ' token',
    ases.unmetered != null && '未计量 ' + ases.unmetered + ' 次',
    ...(failed ? [] : sourceNotes(ases)),
  ];
  return entries.filter(Boolean).join(' · ');
}

// Platform polling and the browser's cache reads have different clocks.
function mountEvalProgress(request, reload, detail) {
  const panel = element('section', undefined, 'eval-live');
  const head = element('div', undefined, 'eval-head-top');
  const elapsed = element('span', undefined, 'note');
  const cards = element('div', undefined, 'eval-live-cards');
  const notice = element('span', undefined, 'note');
  notice.setAttribute('role', 'status');
  let selected, sending = false, rows = [], feedbackUntil = 0;
  const refresh = button('刷新进度', async () => {
    const id = selected?.id;
    if (!id || sending) return;
    sending = refresh.disabled = true;
    notice.textContent = '正在请求同步…';
    try {
      const response = await request('/api/eval/jobs/' + id + '/refresh-progress', {});
      if (selected?.id !== id) return;
      notice.textContent = response.queued ? '已请求刷新 ' + response.queued + ' 条运行记录。' : '已有同步请求或本轮已结束。';
      await reload();
    } catch (error) {
      if (selected?.id === id) notice.textContent = launchErrorText(error);
    } finally {
      if (selected?.id === id) {
        sending = false;
        feedbackUntil = Date.now() + 6000;
        tick();
      }
    }
  });
  refresh.title = '只读取已接收的运行，不重新提交或判题';
  head.append(element('strong', '运行进度'), elapsed, refresh);
  panel.append(head, cards, notice);
  panel.hidden = true;
  byId('eval-job-progress').after(panel);

  function tick() {
    if (!selected || panel.hidden) return;
    const now = Date.now() / 1000;
    const age = stamp => Math.max(0, Math.floor(now - stamp));
    const changes = {initial: '首次收到状态', status: '阶段变化', attempt: '答题记录更新', event: '平台事件更新',
      tool_calls: '工具次数更新', model_calls: '模型请求数更新', tokens_total: 'Token 更新', log: '日志增长'};
    const clock = stamp => stamp ? new Date(stamp * 1000).toLocaleTimeString('zh-CN', {hour12: false}) : '待同步';
    const active = rows.filter(({round}) => round.live);
    const pending = active.length > 0 && active.every(({round}) => round.live.pending);
    refresh.disabled = sending || !selected.can_sync || pending || !active.length;
    refresh.textContent = sending || pending ? '同步中…' : '刷新进度';
    elapsed.textContent = '任务已用时 ' + evalDuration(age(selected.created_at)) +
      (selected.can_sync ? ' · 约每 15 秒查一次平台' : ' · 同步已暂停');
    if (!sending && Date.now() >= feedbackUntil) notice.textContent = '';
    for (const {round, timing, warning} of rows) {
      const live = round.live;
      const checked = live?.checked_at ?? round.synced_at;
      const changed = round.progress_at;
      const since = changed ? evalDuration(age(changed)) + '前' + (changes[live?.change] ?? '有变化') : '等待首次同步';
      timing.textContent = '平台同步 ' + clock(checked) + (live && checked ? '（' + evalDuration(age(checked)) + '前）' : '')
        + (live ? ' · ' + since : '');
      let note = '';
      if (live && selected.can_sync) {
        if (live.incomplete || round.events_error || checked && age(checked) >= 60) {
          note = '平台数据未及时同步，显示上次取得的记录。暂时无法判断执行进度。';
        } else if (changed && checked - changed >= 300) {
          note = round.status === 'running' ? '平台仍有响应，超过 5 分钟未看到新进展。可能在等待模型，或平台未回传中间数据。可核对执行机实时日志。'
            : '平台仍有响应，当前阶段超过 5 分钟未见变化。';
        }
      }
      warning.hidden = !note;
      warning.textContent = note;
    }
  }

  function draw(job) {
    if (job?.id !== selected?.id) {
      sending = false;
      feedbackUntil = 0;
      notice.textContent = '';
    }
    selected = job;
    rows = [];
    cards.replaceChildren();
    panel.hidden = !job || Boolean(job.finished_at) || job.experiment?.formal || job.experiment?.batch ||
      !(job.arms ?? [job]).some(arm => arm.rounds.some(r => r.live));
    if (panel.hidden) return;
    for (const arm of job.arms ?? [job]) {
      const name = job.experiment?.arms[arm.index]?.name ?? job.experiment_arm?.name ??
        (job.arms ? planName(arm).name : job.spec.version);
      for (const round of arm.rounds) {
        if (!round.live && arm.rounds.length > 1) continue;
        const card = element('div', undefined, 'eval-live-card');
        const title = element('div', undefined, 'eval-head-top');
        const timing = element('div', undefined, 'note');
        const warning = element('div', undefined, 'eval-notice');
        const eid = round.evaluation_id;
        title.append(element('strong', name + (arm.rounds.length > 1 ? ' · 第 ' + round.rep + ' 轮' : '')),
          evalPill(evalTone(round.status), evalStatus(round.status)));
        if (eid) title.append(button('平台 ' + eid + ' · 日志',
          () => detail.openLog({id: arm.id, spec: job.spec}, round), 'link-button'));
        const info = round.live ?? round.run ?? round;
        const counts = element('div', undefined, 'eval-live-counts');
        for (const [key, unit] of [['model_calls', ' 次模型请求'], ['tool_calls', ' 次工具调用'],
          ['tokens_total', ' Token'], ['log_bytes', ' 字节日志']]) {
          if (Number.isFinite(info[key])) counts.append(element('span', number.format(info[key]) + unit));
        }
        if (!counts.childElementCount) counts.textContent = '平台暂未返回用量和日志大小';
        card.append(title, counts, timing, warning);
        rows.push({round, timing, warning});
        cards.append(card);
      }
    }
    tick();
  }
  return {draw, tick};
}

function mountEvalJob(request, choose, reload) {
  const report = byId('eval-job-report');
  const logs = byId('eval-job-logs');
  const logsNote = byId('eval-job-logs-note');
  const stop = byId('eval-job-stop');
  const parent = byId('eval-job-parent');
  const status = byId('eval-job-status');
  const body = byId('eval-job-rounds');
  const detail = mountEvalDetail(request);
  const progress = mountEvalProgress(request, reload, detail);
  let shown;

  function reset() {
    shown = undefined;
    progress.draw();
    byId('eval-job-title').textContent = '公司评测任务';
    byId('eval-job-meta').textContent = '正在读取任务';
    status.textContent = '';
    status.hidden = report.hidden = stop.hidden = parent.hidden = byId('eval-job-progress').hidden = true;
    logs.hidden = logsNote.hidden = true;
    body.replaceChildren();
    evalTiles([]);
    showLaunchError('eval-job-error');
  }

  function drawSteps(job) {
    const list = byId('eval-job-progress');
    list.hidden = job.spec.program !== 'ases' || Boolean(job.runner_fault);
    const stages = [['uploading', '打包上传'], ['queued', '排队'], ['running', '做题'],
      ...(job.spec.start_judge === false ? [] : [['judging', '判题']]), ['done', '完成']];
    const current = {confirming: 'queued', collecting: 'judging', agent_done: 'done', partial: 'done', failed: 'done', aborted: 'done'}[job.status]
      ?? job.status;
    const index = stages.findIndex(([stage]) => stage === current);
    list.replaceChildren(...stages.map(([, label], position) => {
      const step = element('li', label);
      step.dataset.state = position < index || current === 'done' ? 'past' : position === index ? 'now' : 'next';
      if (position === index) step.setAttribute('aria-current', 'step');
      return step;
    }));
    if (job.finished_at && job.status !== 'done' && job.status !== 'agent_done') list.hidden = true;
  }

  function drawHead(job) {
    byId('eval-job-title').textContent = job.experiment?.title || job.experiment_arm?.name || job.spec.label
      || (job.kind === 'ablation' ? '能力对比 · ' : '') + suiteDisplay(job.spec.eval_set);
    status.className = `pill pill-${evalTone(job.status)}`;
    status.textContent = evalStatus(job.status);
    if (job.experiment_metrics?.check?.preflight_blocked || blockedPair(job)) {
      status.className = 'pill pill-bad';
      status.textContent = job.arms?.some(arm => arm.rounds.some(r => r.delivery?.sync_retry || r.delivery?.guard_rejected)) ?
        '平台未接收' : '未提交到平台';
    } else if (job.runner_fault) {
      status.className = 'pill pill-bad';
      status.textContent = job.status === 'aborted' ? '平台未能获取程序包 · 已停止' : '平台未能获取程序包';
    } else if (job.experiment?.key === 'quick' && job.finished_at && ['waiting', 'running'].includes(job.diagnosis?.status)) {
      status.className = 'pill pill-run';
      status.textContent = job.diagnosis.status === 'waiting' ? '等待分析材料' : '正在分析';
    }
    status.hidden = false;
    report.hidden = job.experiment?.formal === true;
    report.href = `/api/jobs/${job.id}/report`;
    logs.hidden = logsNote.hidden = !job.can_download_logs;
    if (job.can_download_logs) {
      logs.href = `/api/eval/jobs/${job.id}/logs.zip`;
      logs.download = `ases-logs-${job.id}.zip`;
      logsNote.textContent = '原始日志未脱敏，可能含模型请求、响应、代码和凭据，仅供内网分析。' +
        (!job.can_sync ? '未连接原平台，当前只能导出本机快照。' :
          !job.finished_at ? '任务进行中，仅打包当前可读取的记录。' : '缺失或未取全的文件见包内 manifest.json。');
    }
    stop.hidden = Boolean(job.finished_at);
    parent.hidden = !job.group;
    const tasks = job.spec.tasks?.length;
    const program = job.spec.program === 'ases' ? 'ASES' : evalEngine(job.spec.agent_engine) + ' · ' + job.spec.version;
    byId('eval-job-meta').textContent = [
      job.kind === 'ablation' || job.experiment_arm ? null : program,
      job.experiment && suiteDisplay(job.spec.eval_set), job.spec.model, tasks ? `${tasks} 题` : '整套题',
      job.experiment && `${job.spec.repeats.length} 轮 · ${job.arms.length} 组`,
      job.suite_note,
      new Date(job.created_at * 1000).toLocaleString('zh-CN', {dateStyle: 'medium', timeStyle: 'short'}) + ' 开始',
    ].filter(Boolean).join(' · ');
    if (job.group && job.spec.abilities && !job.experiment_arm) {
      const {name, note} = planName({abilities: job.spec.abilities});
      byId('eval-job-title').textContent = [name, note].filter(Boolean).join('，');
    }
    showLaunchError('eval-job-error', job.can_sync || job.finished_at ? '' : '请恢复该任务原来的平台地址以继续同步。');
    drawSteps(job);
  }

  // Redrawing must not close what the user opened.
  function replaceBody(nodes) {
    const open = new Set([...body.querySelectorAll('details[data-key][open]')].map(node => node.dataset.key));
    body.replaceChildren(...nodes);
    for (const node of body.querySelectorAll('details[data-key]')) if (open.has(node.dataset.key)) node.open = true;
  }

  function publicDelivery(state) {
    const keys = ['source', 'slot', 'receipt_slot', 'receipt_hash', 'size', 'expected_size', 'size_conflict',
      'hash_matches', 'cli_hash_matches', 'version_conflict', 'documented', 'listing', 'inventory',
      'implicit_kind', 'json_base64', 'v1', 'download_matches', 'download_unavailable',
      'theseus_sync', 'sync_status', 'sync_retry', 'registration_pending', 'guard_rejected', 'guarded_submit', 'submit_only',
      'controller_status',
      'query', 'form', 'path_kind', 'file_field', 'method', 'raw', 'run_version_matches', 'error', 'blocked'];
    const facts = Object.fromEntries(keys.filter(key => state[key] != null).map(key => [key, state[key]]));
    if (state.run_version_id != null && state.version_id != null) {
      facts.run_id_matches_version = state.run_version_id === state.version_id;
    }
    return facts;
  }

  function blockedPair(job) {
    return job.experiment?.key === 'smoke' && job.arms?.length === 2 && job.arms.every(arm =>
      arm.rounds.length === 1 && arm.rounds[0].delivery?.blocked && !arm.rounds[0].evaluation_id &&
      !arm.rounds[0].registration_id);
  }

  async function readDelivery(arm, round) {
    const current = await request('/api/eval/jobs/' + arm.id + '/' + round.rep + '/delivery')
      .catch(() => ({error: 'readback_unavailable'}));
    const original = round.delivery?.version_id;
    if (original != null && current.version_id != null && original !== current.version_id)
      current.version_conflict = true;
    return current;
  }

  function binaryOnly(state) {
    return state.slot === 'missing' && !state.version_conflict && !state.size_conflict &&
      state.hash_matches === true && state.inventory?.current_cli === 0 && state.inventory.total === 1 &&
      state.inventory.other_entries?.some(entry => entry.kind === 'binary' && entry.hash_matches === true &&
        entry.version_matches !== false && entry.size_matches !== false);
  }

  function deliveryFinding(state, presentHint = '请核对执行器当时查询的版本和下载来源。') {
    if (state.error) return '本次未能回读版本，请核对平台连接和版本记录。';
    if (state.version_conflict || state.run_version_matches === false || state.run_id_matches_version === false)
      return '所查版本与运行或产物不一致，请核对版本编号和标签。';
    if (state.inventory?.current_cli > 1) return '版本有多个当前 cli_package，无法确定执行器会下载哪一个。';
    if (state.download_unavailable) return '无法下载 cli_package，请核对下载接口和权限。';
    if (state.download_matches === false) return '下载的 cli_package 与本地程序的字节数或 SHA-256 不一致。';
    if (state.hash_matches === false || state.receipt_hash === false || state.size_conflict)
      return '文件校验不一致，请核对实际上传的程序。';
    if (state.controller_status === 'failed') return '控制机未能完成程序核验，已停止提交。';
    if (state.controller_status === 'not_checked') return '网页端程序检查未通过，未调用控制机。';
    if (state.guard_rejected) return state.submit_only || state.controller_status ? '提交服务仍未找到执行侧程序，请核对后端实例和版本标签。' :
      '两次提交均被拒绝。网页端已收到文件，执行侧仍找不到 cli_package。';
    if (state.controller_status === 'repaired') return '控制机已补齐 cli_package，执行侧下载校验通过。';
    if (state.controller_status === 'verified') return '控制机已核对执行侧下载文件的大小和 SHA-256。';
    if (state.guarded_submit && state.sync_status === 'not_reported')
      return '平台未返回同步状态。是否接收以运行编号为准，实际使用的程序请查看执行日志。';
    if (state.theseus_sync === false && state.blocked)
      return (state.sync_retry ? '补传后仍未确认执行侧同步。' : '平台未确认执行侧同步。') +
        '请检查上传回执 theseus_sync 以及执行侧的版本记录。';
    if (state.theseus_sync === true && !state.blocked)
      return '平台已确认同步到执行侧。是否运行了指定程序以执行日志为准。';
    if (state.inventory?.http_status === 404) return '版本产物清单返回 HTTP 404，无法核实 cli_package。';
    if (state.receipt_slot === 'missing') return '上传回执未登记为 cli_package，请核对平台上传方式。';
    if (state.slot === 'missing') {
      const others = state.inventory?.other_entries ?? [];
      const matched = others.find(item => item.hash_matches && item.size_matches !== false && item.version_matches !== false);
      if (matched) {
        const kind = matched.kind === 'custom' ? '其他类型' : matched.kind;
        if (kind === 'binary' && !state.path_kind && !state.form && !state.query && state.file_field === 'file') {
          if (state.source === 'upload' && state.implicit_kind && binaryOnly(state))
            return '文件上传成功，哈希一致。没有记录到 theseus_sync，网页端的 binary 清单无法确认执行侧同步状态。';
          const tip = state.blocked && state.source === 'preflight' ? '已跳过重复上传。' : '';
          return '网页端 binary 与本次程序的 SHA-256 一致。' + tip + '这份清单无法确认执行侧是否拥有 cli_package。';
        }
        return '清单中有一份 ' + kind + ' 与 ASES 程序的 SHA-256 相同，但缺少当前 cli_package。请平台核对产物类型映射。';
      }
      if (state.inventory?.total === 1 && others.length === 1) {
        const other = others[0];
        const kind = other.kind === 'custom' ? '其他类型的产物' : other.kind;
        const result = other.version_matches === false ? '所属版本不一致' : other.size_matches === false ?
          '文件大小与版本记录不一致' : other.hash_matches === false ? '哈希与 ASES 程序不一致' : '没有可核实的 SHA-256';
        return '清单中只有一份 ' + kind + '，' + result + '。请平台核对 cli_package 登记。';
      }
      const reason = state.inventory?.total === 0 ? '产物清单为空' : state.inventory?.historical_cli ?
        '只有历史 cli_package' : '没有当前 cli_package';
      return (state.hash_matches ? '版本文件哈希匹配，' : '') + reason + '。请平台核对上传后登记的产物类型。';
    }
    if (state.slot === 'present' && !state.cli_hash_matches && (state.receipt_slot === 'binary' ||
        state.inventory?.other_entries?.some(item => item.kind === 'binary' && item.hash_matches))) {
      return '清单中有 cli_package，但只有 binary 的校验值可核对。请平台补充 cli_package 的 SHA-256。';
    }
    if (state.slot === 'present') return '当前能查到 cli_package。' + presentHint;
    return '接口未提供可核实的 cli_package 信息，请平台核对版本产物记录。';
  }

  function executionPanel(panel, job, arm, round, inspect) {
    const reads = round.reads;
    const blocked = round.delivery?.blocked;
    if (!job.finished_at || !reads || job.experiment?.formal ||
        round.status === 'aborted' && !reads.length && !round.runner_fault) return;
    const labels = {
      list_error: '无法读取产物清单', download_error: '下载做题日志失败', read_error: '读取失败',
      missing_log: '产物清单里没有 agent_log', historical_only: '只有历史日志，未采用',
      invalid_id: '做题日志缺少有效编号', ambiguous_log: '有多份当前日志，无法确认',
      wrong_attempt: '日志与本次答题编号不符', clipped: '日志过大，未能读取到末尾',
      empty_log: '日志为空', unrecognized: '日志格式无法识别', no_ases: '已读到事件，缺少 ASES 执行字段',
      opencode_text: '检测到 OpenCode 终端输出，不能证明 ASES 已执行',
      parsed: '已读到 ASES 执行字段', legacy_unknown: '旧版未记录失败原因', not_collected: '尚未采集日志',
    };
    const patch = {nonempty: '补丁非空', empty: '补丁为空', listed: '无法核实补丁内容', missing: '未列出补丁', ambiguous: '多份补丁'};
    const box = element('div', undefined, 'eval-execution');
    if (!blocked) box.append(element('strong', '执行记录'));
    if (!reads.length && !blocked && round.status !== 'aborted') {
      box.append(element('p', '尚未收到可用的答题编号。可尝试从原运行补取。', 'note'));
    }
    const formats = {json: 'JSON', terminal: '终端文本', text: '普通文本', binary: '二进制', gzip: 'gzip 压缩文件'};
    for (const read of reads) {
      const parts = ['答题编号 ' + read.attempt, read.platform_passed == null ? '未判题' : read.platform_passed ?
        '平台判题通过' : '平台判题未通过', round.runner_fault && '不计入 ASES 成绩',
        read.pending ? '正在补取日志' : labels[read.code], read.http_status && 'HTTP ' + read.http_status,
        read.read_bytes != null && '读取 ' + number.format(read.read_bytes) + ' 字节',
        formats[read.format?.kind], patch[read.patch], read.failures && '累计未取全 ' + read.failures + ' 次',
        read.checked_at && new Date(read.checked_at * 1000).toLocaleTimeString('zh-CN') + ' 检查'];
      const line = element('p', parts.filter(Boolean).join(' · '), 'note');
      const open = button('查看过程与文件', () => detail.open({...arm, spec: job.spec}, round,
        {id: read.attempt, short_id: '答题编号 ' + read.attempt, resolved: read.platform_passed, status: round.status}), 'link-button');
      line.append(' ', open);
      box.append(line);
      if (read.ases) box.append(element('p', executionStats(read.ases, read.failed), 'note'));
    }
    const failure = element('p', undefined, 'launch-error');
    failure.hidden = true;
    const refresh = button('补取执行记录', async () => {
      refresh.disabled = true;
      failure.hidden = true;
      try {
        await request('/api/eval/jobs/' + arm.id + '/' + round.rep + '/refresh-traces', {});
        await reload();
      } catch (error) {
        failure.textContent = launchErrorText(error);
        failure.hidden = false;
        refresh.disabled = false;
      }
    });
    refresh.classList.add('eval-read-again');
    refresh.disabled = !job.can_sync || reads.some(read => read.pending) ||
      ['running', 'waiting'].includes(job.diagnosis?.status);
    const save = button('下载执行诊断', async () => {
      save.disabled = true;
      try {
        const recorded = publicDelivery(round.delivery ?? {});
        const current = round.runner_fault || blocked ? publicDelivery(await inspect()) : undefined;
        downloadEvalJson('ases-execution.json', {
          runner_fault: round.runner_fault, local_binary: round.delivery?.local_binary === true,
          delivery: {recorded, current},
          reads: reads.map(({attempt, checked_at, ...facts}) => facts),
          check: job.experiment_metrics?.check, analysis: job.diagnosis?.source,
          excluded_from_ases: Boolean(round.runner_fault || blocked),
        });
      } finally { save.disabled = false; }
    });
    save.classList.add('eval-execution-save');
    save.disabled = reads.some(read => read.pending);
    if (!blocked && (round.status !== 'aborted' || reads.length)) box.append(refresh);
    box.append(save, failure, element('small', '只读取原任务，不会重新提交或判题。' +
      (blocked ? '下载时重新核对版本产物，不会上传文件。' :
        round.runner_fault ? '诊断中可以查看平台能否取到程序包。即使后来取到日志，这轮成绩仍不计入结果。' :
        job.experiment || job.experiment_arm ? '补取后按原方案更新分析。' : '') +
      '执行诊断不含平台编号、题目和日志原文。'));
    panel.append(box);
  }

  function deliveryPanels(job) {
    const panels = [];
    const quick = job.experiment?.key === 'quick';
    for (const arm of job.arms ?? [job]) for (const round of arm.rounds) {
      const {runner_fault: fault, delivery = {}, evaluation_id: eid, progress_at: changed, synced_at: synced} = round;
      if (!delivery.blocked && (!eid || (!fault && !quick && (job.arms || job.spec.program !== 'ases')))) continue;
      const version = round.version ?? arm.version ?? job.spec.version;
      const line = [eid ? '平台编号 ' + eid : delivery.sync_retry || delivery.guard_rejected ? '平台拒绝缺包请求（HTTP 422）' : '未提交评测',
        round.task, '第 ' + (round.repeat_index ?? round.rep) + ' 轮'];
      if (eid) line.push('平台状态 · ' + evalStatus(round.status));
      if (delivery.version_id) line.push('版本编号 ' + delivery.version_id);
      if (delivery.size) line.push(number.format(delivery.size) + ' 字节');
      if (delivery.download_matches != null) line.push(delivery.download_matches ? '下载文件校验通过' : '下载文件校验失败');
      else if (delivery.hash_matches != null) line.push(delivery.hash_matches ? '文件哈希一致' : '文件哈希不一致');
      const title = delivery.guard_rejected ? '执行侧缺少程序包' : delivery.blocked && delivery.sync_retry ? '缺包补传未能完成下发' :
        delivery.blocked ? '程序未通过提交前检查' : fault === 'missing_cli_package' ? '平台找不到程序包（cli_package）' :
        fault ? '执行器回退到了本地 OpenCode' : '程序与平台进度';
      const panel = evalSection(title, line.join(' · '));
      panel.classList.add('eval-delivery');
      const finding = element('p', '', 'note');
      async function inspect() {
        finding.textContent = '正在核对当前版本产物…';
        const current = await readDelivery(arm, round);
        const facts = publicDelivery(current);
        const hint = delivery.blocked ? '原任务没有已接收的运行记录。' : '是否运行 ASES 以执行日志为准。';
        finding.textContent = '最新检查 · ' + deliveryFinding(facts, fault ? undefined : hint);
        return current;
      }
      if (delivery.blocked) {
        const reason = deliveryFinding(delivery);
        panel.append(element('p', reason, 'eval-notice eval-notice-bad'));
        const error = round.error || arm.errors?.[0];
        if (error && error !== reason && !delivery.guard_rejected) panel.append(element('p', error, 'note'));
        panel.append(finding);
        executionPanel(panel, job, arm, round, inspect);
        panels.push(panel);
        continue;
      }
      if (fault) {
        let action = '';
        if (round.abort_failed) action = '停止请求未成功，请到平台核对。';
        else if (!['aborted', 'failed', 'done', 'partial'].includes(round.status)) {
          action = round.abort_attempted ? '已请求停止，等待平台确认。' :
            delivery.auto_stop ? '即将请求停止这次联调。' : '建议停止本轮，保留记录。';
        }
        const reason = delivery.local_binary ? '平台已回退到本地程序。' : '无法确认本轮使用了上传的程序。';
        panel.append(element('p', reason + '结果已排除。' + action +
          (quick ? '本次不做 ASES 模型分析。' : ''), 'eval-notice eval-notice-bad'));
      }
      const slot = delivery.controller_status ? deliveryFinding(delivery) :
        delivery.theseus_sync === true ? (delivery.sync_retry ? '补传后平台已确认执行侧同步。' : '平台已确认执行侧同步。') :
        delivery.slot === 'present' ? '已查到 cli_package。' : '网页端清单无法确认执行侧的 cli_package。';
      const hint = fault ? '请平台同事核对版本编号、上传产物类型和执行器的下载来源。' : '是否运行 ASES 以执行日志为准。';
      finding.textContent = (delivery.source ? slot : '当时未记录上传检查。') + hint;
      panel.append(finding);
      const time = stamp => new Date(stamp * 1000).toLocaleTimeString('zh-CN');
      const clock = [synced && '上次同步 ' + time(synced), changed && '上次进展 ' + time(changed)].filter(Boolean);
      const counters = round.run ?? round;
      if (Number.isFinite(counters.tokens_total)) clock.push(evalCount(counters.tokens_total) + ' token');
      if (Number.isFinite(counters.tool_calls)) clock.push(counters.tool_calls + ' 次工具调用');
      if (clock.length) panel.append(element('p', clock.join(' · '), 'note'));
      if (round.events_error) panel.append(element('p', round.events_error, 'eval-notice'));
      if (!fault && !job.finished_at && changed && synced - changed >= 300 && ['queued', 'running'].includes(round.status)) {
        panel.append(element('p', '连续 ' + evalDuration(synced - changed) + ' 没有新进展。请核对执行器、容器和模型代理日志。', 'eval-notice'));
      }
      const log = button('查看运行日志', () => detail.openLog({id: arm.id, spec: job.spec}, round));
      const save = button('下载取包诊断', async () => {
        save.disabled = true;
        try {
          const current = await inspect();
          downloadEvalJson('ases-delivery-' + eid + '.json', {
            evaluation_id: eid, version, status: round.status, runner_fault: fault, recorded: delivery, current,
            synced_at: synced, progress_at: changed, abort_attempted: round.abort_attempted, abort_failed: round.abort_failed,
          });
        } finally { save.disabled = false; }
      });
      save.classList.add('eval-delivery-save');
      panel.append(log, save, element('small', '诊断文件仅含版本、运行编号及检查结果，供平台同事排查。'));
      executionPanel(panel, job, arm, round, inspect);
      panels.push(panel);
    }
    return panels;
  }

  function drawRun(job) {
    if (job.rounds[0]?.state) {
      const table = evalTable(['题目', '轮次', '平台判题', '执行核验', '记录'], 'eval-results');
      const verified = job.rounds.filter(r => r.check.verified);
      const passed = verified.filter(r => r.check.passed).length;
      evalTiles([['通过 / 已核实', passed + ' / ' + verified.length, '仅统计执行已核实的作答'],
        ['总作答数', job.rounds.length, '含待核实和已排除的作答']]);
      for (const round of job.rounds) {
        const read = round.reads?.[0];
        const outcome = read?.platform_passed == null ? '—' : read.platform_passed ? '通过' : '未通过';
        const state = round.check.verified ? '已核实' : round.code ? '已排除（' + round.code + '）' :
          round.state === 'collecting' ? '待取执行记录' : evalStatus(round.status);
        const open = read ? button('看过程', () => detail.open(job, round, {id: read.attempt,
          short_id: round.task, resolved: read.platform_passed}), 'link-button') : '—';
        evalRow(table.body, round.task, [round.repeat_index, outcome, state, open]);
      }
      replaceBody([evalSection('逐题结果', '平台判题和执行核验分别列出。', table.wrap), ...deliveryPanels(job)]);
      return;
    }
    const valid = job.rounds.filter(round => !round.runner_fault);
    const attempts = valid.flatMap(round => round.attempts);
    const passed = attempts.filter(row => evalOutcome(row).tone === 'good').length;
    const graded = attempts.filter(row => ['good', 'bad'].includes(evalOutcome(row).tone)).length;
    const sum = key => valid.some(round => round.run[key] != null)
      ? valid.reduce((total, round) => total + (round.run[key] ?? 0), 0) : null;
    const each = key => attempts.length && sum(key) != null ? sum(key) / attempts.length : null;
    const ended = job.rounds.filter(round => ['complete', 'rejected', 'unconfirmed', 'ambiguous'].includes(round.phase)).length;
    evalTiles([
      ['通过', graded ? `${passed} / ${graded}` : '—', graded ? evalPercent(passed / graded) : '还没有判题结果'],
      ['轮次', `${ended} / ${job.rounds.length}`, '已完成的轮数'],
      ['每题 token', evalCount(each('tokens_total')), ''],
      ['每题调用工具', each('tool_calls') == null ? '—' : `${Math.round(each('tool_calls'))} 次`, ''],
      ['总用时', evalDuration((job.finished_at ?? Date.now() / 1000) - job.created_at), job.finished_at ? '' : '还在进行'],
    ]);

    const problems = job.rounds.flatMap(round => round.delivery?.blocked ? [] :
      [round.error, round.run.error].filter(Boolean).map(text => [round, text]));
    const nodes = problems.map(([round, text]) => element('p', `第 ${round.rep} 轮：${text}`, round.phase === 'active' || round.phase === 'confirm'
      ? 'eval-notice' : 'eval-notice eval-notice-bad'));

    nodes.unshift(...deliveryPanels(job));
    const names = [...new Set(attempts.map(evalTaskName))];
    if (names.length) {
      const one = job.rounds.length === 1;
      const {wrap, body: rows} = evalTable(['题目', ...job.rounds.map(round => one ? '结果' : `第 ${round.rep} 轮`)], 'eval-results');
      for (const name of names) {
        evalRow(rows, name, job.rounds.map(round => {
          if (round.runner_fault) return element('span', '已排除', 'note');
          const row = round.attempts.find(item => evalTaskName(item) === name);
          if (!row) return element('span', '—', 'note');
          const {tone, mark, text} = evalOutcome(row);
          const open = evalPill(tone, `${mark} ${text}`, 'button');
          open.setAttribute('aria-label', `${name} 第 ${round.rep} 轮 ${text}，看过程`);
          open.addEventListener('click', () => detail.open(job, round, {...row, id: row.id ?? row.attempt_id}));
          return [open, element('span', '看过程', 'eval-more-hint')];
        }));
      }
      nodes.push(evalSection('逐题结果', '点一下结果，可以看这道题的每一步、改了哪些代码、判题输出和日志。', wrap));
    } else if (!job.runner_fault) nodes.push(evalSection('逐题结果', '', element('p', '还没有收到逐题结果。', 'note')));

    for (const round of job.rounds) {
      const box = element('details', undefined, 'card eval-events');
      box.dataset.key = `events-${round.rep}`;
      const label = [`第 ${round.rep} 轮的平台记录`, evalStatus(round.status), round.evaluation_id && `编号 ${round.evaluation_id}`,
        round.synced_at && `${new Date(round.synced_at * 1000).toLocaleTimeString('zh-CN')} 更新`];
      box.append(element('summary', label.filter(Boolean).join(' · ')));
      if (round.events_error) box.append(element('p', round.events_error, 'launch-error'));
      const list = element('ol', undefined, 'eval-event-list');
      for (const event of round.events) {
        const stamp = event.created_at ?? event.ts;
        const date = new Date(typeof stamp === 'number' ? stamp * 1000 : stamp);
        const said = event.message ?? event.detail ?? event.msg ?? event.text;
        const item = element('li');
        item.append(element('time', Number.isNaN(date.valueOf()) ? '' : date.toLocaleTimeString('zh-CN')),
          element('span', typeof said === 'string' && said ? said : evalStatus(event.event_type ?? event.type ?? event.kind)));
        list.append(item);
      }
      if (round.events.length) box.append(list);
      else if (!round.events_error) box.append(element('p', '平台还没有返回记录。', 'note'));
      if (round.evaluation_id) box.append(button('看平台运行日志', () => detail.openLog(job, round)));
      nodes.push(box);
    }
    replaceBody(nodes);
  }

  // These act only when the model calls them. The others also change what the model is told.
  const toolOnly = new Set(['experts', 'consult', 'recursive']);

  // One plain sentence per plan. Only differences the sign test supports are called differences.
  function verdictOf(arm, reference) {
    if (!arm.versus) return {tone: 'idle', text: '对照'};
    const {off, only} = planName(arm);
    const ability = off && planName(reference).name === '全部打开' ? off
      : only && planName(reference).name === '全部关闭' ? only : null;
    const coupled = Boolean(planName(arm).note);
    const uses = ability && !coupled && (off ? reference : arm).uses;
    if (uses?.traced && toolOnly.has(ability) && !(uses.abilities?.[ability]?.runs > 0)) {
      return {tone: 'warn', text: `「${abilityName(ability)}」一次都没用上，分数变化多半和它无关`};
    }
    const name = ability ? `「${abilityName(ability)}」${coupled ? '这几项' : ''}` : '';
    const changed = arm.versus.better + arm.versus.worse;
    if (arm.versus.verdict === 'too_few') return {tone: 'idle', text: `只有 ${changed} 题结果不同，还不能下结论`};
    if (arm.versus.verdict === 'unclear') return {tone: 'idle', text: name ? `看不出${name}有作用` : '差别不明显'};
    const better = arm.versus.verdict === 'better';
    if (!name) return {tone: better ? 'good' : 'bad', text: better ? '比对照好' : '比对照差'};
    const useful = off ? !better : better;
    return {tone: useful ? 'good' : 'bad', text: useful ? `${name}有用` : `${name}可能帮倒忙`};
  }

  function manualComparison(job) {
    const [reference] = job.arms;
    const runs = job.arms.reduce((total, arm) => total + arm.stats.runs, 0);
    const graded = job.arms.reduce((total, arm) => total + arm.stats.graded, 0);
    const ended = job.arms.reduce((total, arm) => total + arm.rounds.filter(round => ['done', 'partial', 'failed', 'aborted', 'agent_done'].includes(round.status)).length, 0);
    const best = job.arms.filter(arm => arm.stats.pass_rate != null).sort((a, b) => b.stats.pass_rate - a.stats.pass_rate)[0];
    evalTiles([
      ['方案', `${job.arms.length} 种`, job.spec.repeats.length > 1 ? `每题做 ${job.spec.repeats.length} 轮` : '每题做 1 轮'],
      ['运行进度', `${ended} / ${job.arms.length * job.spec.repeats.length}`, `已判 ${graded} 次 / 已做 ${runs} 次`],
      ['对照的通过率', evalPercent(reference.stats.pass_rate), planName(reference).name],
      ['通过率最高', evalPercent(best?.stats.pass_rate), best ? planName(best).name : ''],
    ]);

    const summary = evalTable(['方案', '通过率', '比对照', '结论', '每题用量'], 'eval-plans');
    for (const arm of job.arms) {
      const {name, note} = planName(arm);
      const open = button(name, () => choose('eval', arm.id), 'link-button');
      const heading = [open, element('small', [note, arm.status !== 'done' && evalStatus(arm.status), arm.stats.broken && `${arm.stats.broken} 次运行出错，没算进通过率`]
        .filter(Boolean).join(' · '))];
      const bar = element('div', undefined, 'rate');
      const track = element('span', undefined, 'rate-track');
      const fill = element('span', undefined, arm.index ? 'rate-fill' : 'rate-fill rate-reference');
      fill.style.width = `${(arm.stats.pass_rate ?? 0) * 100}%`;
      track.append(fill);
      bar.append(element('strong', evalPercent(arm.stats.pass_rate)), track,
        element('small', `${arm.stats.passed} / ${arm.stats.graded}`));
      const delta = arm.versus?.delta;
      const points = delta == null ? '—' : `${delta > 0 ? '+' : delta < 0 ? '−' : ''}${Math.round(Math.abs(delta) * 100)} 个百分点`;
      const verdict = verdictOf(arm, reference);
      const pill = evalPill(verdict.tone, verdict.text);
      if (arm.versus) {
        pill.dataset.value = `共同判过 ${arm.versus.tasks} 题`;
        pill.dataset.label = `变好 ${arm.versus.better} 题，变差 ${arm.versus.worse} 题，没变 ${arm.versus.same} 题。p 值 ${arm.versus.p_value.toFixed(3)}，低于 0.05 才算有明显差别。`;
        pill.tabIndex = 0;
      }
      const change = [element('span', points)];
      if (arm.versus) change.push(element('small', `${arm.versus.better} 题变好，${arm.versus.worse} 题变差`));
      const {tokens_per_run: tokens, tool_calls_per_run: calls, seconds_per_run: seconds} = arm.stats;
      const usage = [element('span', tokens == null ? '—' : `${evalCount(tokens)} token`),
        element('small', [calls != null && `${Math.round(calls)} 次工具`, seconds != null && evalDuration(seconds)].filter(Boolean).join(' · '))];
      evalRow(summary.body, heading, [bar, change, pill, usage]);
    }
    return evalSection('哪种方案更好', '点方案名，可以看它每道题的过程。结果不同的题少于 6 道时不下结论。', summary.wrap);
  }

  // Rechecking is read-only. Only the separate launch button can create a new job.
  function pairedDelivery(job, nameOf) {
    const pair = job.arms.map(arm => ({arm, round: arm.rounds[0], recorded: arm.rounds[0].delivery,
      latest: element('span', '尚未复查')}));
    const table = evalTable(['方案与版本', '程序大小', '提交情况', '最新清单'], 'eval-plans');
    for (const {arm, recorded, latest} of pair) {
      const version = recorded.version_id ? '版本编号 ' + recorded.version_id : '版本编号待确认';
      const size = recorded.expected_size ?? recorded.size;
      evalRow(table.body, [nameOf(arm), element('small', version)], [
        size ? number.format(size) + ' 字节' : '—',
        recorded.controller_status === 'failed' ? '控制机核验失败' :
        recorded.controller_status === 'not_checked' ? '未进入控制机核验' :
        (recorded.submit_only || recorded.controller_status) && recorded.guard_rejected ? ['平台拒绝（422）', element('small', '仍缺包，未再上传')] :
          recorded.sync_retry ? ['平台拒绝（422）', element('small', recorded.guard_rejected ? '补传后仍缺包' : '补传未通过')] :
          binaryOnly(recorded) ? ['仅 binary', element('small', 'SHA-256 一致')] : '未通过', latest,
      ]);
    }
    const panel = evalSection('两组均未进入评测队列', '没有已接收的运行记录，本次没有作答或判题结果。', table.wrap);
    panel.classList.add('eval-delivery');
    if (pair.every(({recorded}) => binaryOnly(recorded))) {
      const failed = pair.find(({recorded}) => recorded.guard_rejected || (!recorded.controller_status && recorded.theseus_sync === false));
      panel.append(element('p', failed ? deliveryFinding(failed.recorded) : job.can_retry_delivery ?
        '两份文件的哈希都匹配。缺少执行侧同步回执 theseus_sync，门户在提交前停止。可以用原版本提交，由平台检查 cli_package。' :
        pair[0].round.error || deliveryFinding(pair[0].recorded), 'eval-notice'));
      const repair = job.needs_backend_repair;
      if (repair && !job.auto_repair) {
        const link = element('a', '下载控制机核验与补包脚本', 'link-button');
        link.href = '/api/eval/experiments/' + job.id + '/repair-script';
        link.download = 'eval_cli_repair.py';
        link.id = 'eval-repair-script';
        panel.append(link, element('p', '交给 Eval 管理员在控制机运行。脚本含版本编号、大小和完整 SHA-256，不含程序或凭据。' +
          '默认只读，管理员加 --apply 才会补齐缺失项。请等两组都显示下载核验通过后再提交。', 'note'));
      }
      if (job.can_retry_delivery || repair) {
        const retry = button(job.auto_repair ? '自动补包并按原版本提交' :
          repair ? '已核验两组，按原版本提交' : '用原版本提交两组', async () => {
          retry.disabled = check.disabled = true;
          result.textContent = '正在核对原题、模型和两份程序…';
          try {
            const next = await request('/api/eval/experiments/' + job.id + '/retry-delivery', repair ? {after_repair: true} : {});
            if (shown?.id === job.id) choose('ablation', next.id, true);
          } catch (error) {
            result.textContent = launchErrorText(error);
            retry.disabled = check.disabled = false;
          }
        }, 'primary');
        retry.id = 'eval-retry-pair';
        panel.append(element('p', '将按原题 ' + job.experiment.tasks[0] + ' 和原模型提交两组。' +
          (job.auto_repair ? '控制机只补齐缺失的程序。两组下载校验通过后再提交，不重新打包。' :
            repair ? '不重新打包或上传。' : '只有平台明确拒绝缺包请求才补传一次。') + '重复点击打开同一条任务。', 'note'), retry);
      }
    }
    const result = element('p', '复查只读取原版本清单，不上传文件，也不启动任务。', 'note');
    result.setAttribute('role', 'status');
    const check = button('复查两组程序', async () => {
      check.disabled = true;
      save.hidden = true;
      result.textContent = '正在核对两份版本清单…';
      const rows = await Promise.all(pair.map(async ({arm, round, recorded, latest}) => {
        latest.textContent = '查询中…';
        const state = await readDelivery(arm, round);
        const expected = recorded.expected_size ?? recorded.size;
        const sameVersion = recorded.version_id != null && state.version_id === recorded.version_id;
        const sameSize = expected != null && state.size === expected && !state.size_conflict;
        const verified = sameVersion && sameSize && !state.error && !state.version_conflict &&
          state.slot === 'present' && state.inventory?.current_cli === 1 &&
          state.cli_hash_matches === true && state.hash_matches === true;
        latest.textContent = verified ? 'cli_package 哈希一致' : binaryOnly(state) ? '网页端 binary 匹配' :
          state.error ? '未能读取清单' : !sameVersion || state.version_conflict ? '版本未核实' :
          !sameSize ? '文件大小未核实' : state.inventory?.current_cli > 1 ? '多份 cli_package' :
          state.slot !== 'present' ? '未查到有效 CLI' : 'CLI 哈希未核实';
        return {opencode: job.experiment.arms[arm.index].opencode, recorded: publicDelivery(recorded),
          current: publicDelivery(state), verified};
      }));
      const count = rows.filter(row => row.verified).length;
      result.textContent = '清单可核实的 CLI ' + count + ' / 2。' + (count === 2 ?
        '两份清单均有唯一且哈希匹配的 cli_package。可新建单题联调，启动时仍会检查程序。原任务未重发。' :
        '网页端的 binary 清单无法确认执行侧同步状态。复查不会下发任务。');
      save.onclick = () => downloadEvalJson('ases-paired-delivery.json', {
        submitted: pair.some(({recorded}) => recorded.sync_retry || recorded.guard_rejected), accepted: false, arms: rows,
      });
      save.hidden = false;
      check.disabled = false;
    });
    check.id = 'eval-recheck-pair';
    const save = element('button', '下载两组诊断', 'eval-delivery-save');
    save.type = 'button';
    save.hidden = true;
    panel.append(check, save, result);
    return panel;
  }

  function batchProgress(p) {
    const eta = p.done === p.total ? '已结束' : p.eta_s == null ? '完成至少 3 次有耗时的作答后估算剩余时间' :
      '估算还需 ' + evalDuration(p.eta_s) + '，按已完成作答的耗时中位数计算，未考虑并行和排队';
    const section = evalSection('第 ' + p.current + ' / ' + p.tasks + ' 题 · 已完成 ' + p.done + ' / ' + p.total + ' 次作答', eta);
    for (const group of p.groups) {
      const meter = element('progress');
      meter.max = group.total;
      meter.value = group.done;
      meter.setAttribute('aria-label', group.name);
      const line = element('p', group.name + '　');
      line.append(meter, '　' + group.done + ' / ' + group.total + '，平台判通过 ' + group.passed + '，执行已核实 ' + group.verified);
      section.append(line);
    }
    const s = p.states;
    section.append(element('p', '待提交 ' + (s.pending ?? 0) + ' · 待判题 ' + (s.submitted ?? 0) +
      ' · 待取执行记录 ' + (s.collecting ?? 0) + ' · 工程失败 ' + (s.engineering_failed ?? 0)));
    section.append(element('p', '平台判通过 ' + p.platform_passed + ' 次，执行已核实 ' + p.verified +
      ' 次。只有执行、补丁和判题都已核实的作答才计入成绩。'));
    const list = element('details');
    list.dataset.key = 'batch-excluded';
    list.append(element('summary', '被排除（含工程失败）' + p.excluded.length + ' 次'));
    const reasons = {missing_cli_package: '执行侧缺少程序包', runner_fallback: '执行器改用了本地程序',
      unmetered: '用量计量未通过核验', window_mismatch: '执行窗口或程序配置不符', empty_patch: '补丁为空',
      missing_patch: '无法核实补丁', simulated: '模拟作答', execution_failed: '程序执行异常',
      ungraded: '判题结果缺失', attempt_mismatch: '作答与计划不符', missing_attempt: '缺少答题记录',
      events_unavailable: '缺少执行器事件', run_incomplete: '运行未正常完成', upload_failed: '上传或核验失败',
      unconfirmed: '未确认评测编号', ambiguous: '同标签运行不止一条', rejected: '平台拒绝提交'};
    for (const item of p.excluded) {
      list.append(element('p', '第 ' + item.task + ' 题 · ' + p.groups[item.arm].name + ' · 第 ' + item.rep +
        ' 轮 · ' + (reasons[item.code] ?? '无法核实执行记录') + '（' + item.code + '）' +
        (item.retries ? ' · 已重试 ' + item.retries + ' 次' : '')));
    }
    section.append(list);
    return section;
  }

  function drawComparison(job) {
    const nameOf = arm => job.experiment?.arms[arm.index]?.name ?? planName(arm).name;
    const nodes = job.progress ? [batchProgress(job.progress)] : deliveryPanels(job);
    if (!job.progress && blockedPair(job)) {
      evalTiles([]);
      const original = element('details', undefined, 'card eval-events');
      original.dataset.key = 'original-delivery';
      original.append(element('summary', '查看各组提交情况和单组诊断'), ...nodes);
      replaceBody([pairedDelivery(job, nameOf), original]);
      return;
    }
    const problems = new Map();
    for (const arm of job.arms) {
      if (arm.rounds.length === 1 && arm.rounds[0].delivery?.blocked) continue;
      for (const text of new Set(arm.errors)) problems.set(text, [...problems.get(text) ?? [], nameOf(arm)]);
    }
    for (const [text, names] of problems) {
      nodes.push(element('p', `${names.length > 2 ? `${names.length} 种方案` : names.join('、')}：${text}`, 'eval-notice'));
    }
    if (job.experiment) nodes.push(...renderExperimentReport(job, choose, detail, request, reload));
    else nodes.push(manualComparison(job));

    const paired = job.experiment?.key === 'smoke' ? job.experiment_metrics?.comparisons[0]?.single_task?.arms : null;
    const own = job.arms.filter(arm => arm.abilities && !paired?.[arm.index]?.startup_code &&
      job.experiment?.arms[arm.index]?.opencode !== 'native');
    if (own.some(arm => arm.uses.traced)) {
      const used = evalTable(['方案', ...abilityIds.map(abilityName)], 'eval-uses');
      for (const arm of own) {
        const {traced, abilities} = arm.uses;
        evalRow(used.body, [element('span', nameOf(arm)), element('small', `已读 ${traced} 次日志`)], abilityIds.map(id => {
          if (!arm.abilities.includes(id)) return element('span', '关', 'use use-off');
          if (!traced) return element('span', '…', 'use use-off');
          const count = abilities?.[id]?.runs ?? 0;
          const share = count / traced;
          const idle = !count && toolOnly.has(id);
          const cell = element('span', idle ? '没用上' : `${count} / ${traced}`, `use ${count ? 'use-on' : idle ? 'use-none' : 'use-zero'}`);
          if (count) cell.style.setProperty('--share', share);
          cell.dataset.value = `${abilityName(id)}：${count} / ${traced} 次做题用到`;
          cell.dataset.label = count ? `一共用了 ${abilities[id].calls} 次。` : idle ? '开着，但一次都没用上。分数变化多半和它无关。' : '没调用过它的工具。不过开着时给模型的说明也不同，仍可能影响结果。';
          cell.tabIndex = 0;
          return cell;
        }));
      }
      nodes.push(evalSection('能力调用覆盖', '分子为记录到该能力调用的答题次数，分母为已读取的做题日志数。有些能力也会直接改变提示词或索引。', used.wrap));
    }

    if (job.tasks.length) {
      const grid = evalTable(['题目', ...job.arms.map(nameOf)], 'eval-grid');
      for (const [index, {task, cells}] of job.tasks.entries()) {
        const title = job.experiment ? `T${index + 1} · ${task}` : task;
        evalRow(grid.body, title, cells.map((cell, i) => {
          if (paired?.[i]?.execution_failed && paired[i].passed === true) {
            return [evalPill('good', '✓ 通过'), element('small', evalExitNote(paired[i]))];
          }
          if (paired?.[i]?.execution_failed) return evalPill('bad', paired[i].startup_code ? '启动失败' : '执行异常');
          if (!cell.graded) return element('span', cell.runs ? '…' : '—', 'note');
          const tone = cell.passed === cell.graded ? 'good' : cell.passed ? 'warn' : 'bad';
          const text = cell.graded === 1 ? (cell.passed ? '✓' : '✗') : `${cell.passed} / ${cell.graded}`;
          return evalPill(tone, text);
        }));
      }
      const box = element('details', undefined, 'card eval-events');
      box.dataset.key = 'tasks';
      box.append(element('summary', `逐题对照（${job.tasks.length} 题）`), grid.wrap);
      nodes.push(box);
    }
    replaceBody(nodes);
  }

  stop.addEventListener('click', async () => {
    if (!shown || !window.confirm('确定要停止吗？平台上正在做的题也会停下来。')) return;
    stop.disabled = true;
    try {
      await request(`/api/jobs/${shown.id}/stop`, {});
      await reload();
    } catch (error) {
      showLaunchError('eval-job-error', launchErrorText(error));
    } finally {
      stop.disabled = false;
    }
  });
  parent.addEventListener('click', () => { if (shown?.group) choose('ablation', shown.group); });

  return {
    reset,
    tick: progress.tick,
    draw(job) {
      shown = job;
      drawHead(job);
      progress.draw(job);
      if (job.kind === 'ablation') drawComparison(job);
      else drawRun(job);
    },
  };
}
