// Everything the platform recorded for one attempt at one task.
function mountEvalDetail(request) {
  const drawer = byId('eval-drawer');
  const tabs = drawer.querySelector('.eval-drawer-tabs');
  const body = byId('eval-drawer-body');
  const toolNames = {Read: '读文件', Edit: '改文件', Write: '新建文件', LS: '看目录', Grep: '搜索', Glob: '找文件', Bash: '运行命令',
    read_symbol: '读函数', callers: '找谁调用它', impact: '查影响范围', read: '按地址读原文', expand: '展开目录',
    ask_region: '问区域专家', consult: '专家会商', board: '共享白板', list_regions: '看分块', done: '交卷'};
  const toolAbility = {read_symbol: 'map', callers: 'map', impact: 'map', read: 'knowledge', expand: 'overview',
    ask_region: 'experts', consult: 'consult', board: 'board'};
  const fileNames = {agent_log: '做题日志', patch: '代码改动', test_stdout: '判题输出', grade: '判题结果'};
  const named = (name, file = name) => ({label: fileNames[name] ?? name, file});
  let base, files, ticket = 0;

  const size = bytes => bytes == null ? '' : bytes >= 1048576 ? `${decimals(bytes / 1048576, 1)} MB` : bytes >= 1024 ? `${Math.round(bytes / 1024)} KB` : `${bytes} 字节`;

  function download(path) {
    const note = element('span', '', 'note');
    note.setAttribute('role', 'status');
    const save = button('下载', async () => {
      save.disabled = true;
      note.textContent = '正在下载…';
      try {
        const response = await fetch(path + '?download=1');
        if (!response.ok) throw new Error(`下载失败（HTTP ${response.status}）。`);
        const blob = await response.blob();
        const link = element('a');
        link.href = URL.createObjectURL(blob);
        link.download = response.headers.get('Content-Disposition')?.match(/filename="([^"]+)"/)?.[1] ?? 'download';
        link.click();
        setTimeout(() => URL.revokeObjectURL(link.href), 60000);
        const limit = response.headers.get('X-ASES-Clipped-At-Bytes');
        note.textContent = limit ? `文件太大，只下载了前 ${number.format(Number(limit) / 1048576)} MB，完整文件请在平台上取` : '';
      } catch (error) {
        note.textContent = launchErrorText(error);
      } finally {
        save.disabled = false;
      }
    }, 'button-link');
    const wrap = element('span');
    wrap.append(save, note);
    return wrap;
  }

  function chip(label, value, className = '') {
    const node = element('span', undefined, `chip ${className}`);
    node.append(element('span', label), element('strong', value));
    return node;
  }

  function wait(text = '正在读取…') {
    body.replaceChildren(element('p', text, 'note'));
  }

  function brief(input) {
    if (typeof input !== 'object' || !input) return '';
    const keys = ['file', 'file_path', 'path', 'command', 'pattern', 'symbol', 'address', 'node', 'region', 'question', 'op', 'prefix', 'summary'];
    const said = keys.filter(key => input[key] != null && input[key] !== '').slice(0, 2)
      .map(key => typeof input[key] === 'string' ? input[key] : JSON.stringify(input[key]));
    return said.join(' · ').replace(/\s+/g, ' ').slice(0, 160);
  }

  function block(label, text, className = '') {
    const wrap = element('div', undefined, 'event-block');
    wrap.append(element('span', label, 'note'), element('pre', text, className));
    return wrap;
  }

  function eventNode(event) {
    if (event.kind !== 'tool') {
      const node = element('li', undefined, `event event-${event.kind}`);
      node.dataset.kind = event.kind;
      node.append(element('span', String(event.n), 'event-n'), element('p', event.text ?? ''));
      return node;
    }
    const ability = toolAbility[event.tool];
    const node = element('li', undefined, `event event-tool${event.error ? ' event-error' : ''}`);
    Object.assign(node.dataset, {kind: 'tool', error: String(Boolean(event.error)), ability: ability ?? ''});
    const box = element('details');
    const line = element('summary');
    line.append(element('strong', toolNames[event.tool] ?? event.tool), element('code', brief(event.input)));
    if (ability) line.append(element('span', abilityName(ability), 'tag'));
    if (event.error) line.append(element('span', '出错', 'tag tag-bad'));
    else if (event.pending) line.append(element('span', '没有返回', 'tag'));
    box.append(line);
    // Long logs: build the text only when it is opened.
    box.addEventListener('toggle', () => {
      if (!box.open || box.children.length > 1) return;
      box.append(block(`参数（${event.tool}）`, JSON.stringify(event.input ?? {}, null, 2)),
        block('返回', event.result || '（空）', event.error ? 'pre-bad' : ''));
      if (event.clipped) box.append(element('p', '内容太长，只显示了一部分。完整内容在「全部文件」的做题日志里。', 'note'));
    });
    node.append(element('span', String(event.n), 'event-n'), box);
    return node;
  }

  function exitInfo(path) {
    const box = element('div');
    const note = element('p', '只读取本次做题日志。报错片段仅在本页显示，不会发送给分析模型。', 'note');
    const load = button('查看程序退出信息', async () => {
      load.disabled = true;
      note.textContent = '正在读取日志末尾的结束事件…';
      try {
        const exit = await request(path);
        const status = exit.failed === true ? '程序报告失败' : exit.failed === false ? '程序报告成功' : '未找到明确的结束状态';
        note.textContent = [status, exit.subtype, exit.turns != null && '解题 ' + exit.turns + ' 轮'].filter(Boolean).join(' · ');
        if (exit.message) box.append(block(exit.clipped ? '报错开头（已截断）' : '程序报错', exit.message, 'pre-bad'));
        else if (exit.failed !== false) box.append(element('p', '没有可读的报错文字，请对照平台退出码和运行日志。', 'note'));
        load.remove();
      } catch (error) {
        note.textContent = launchErrorText(error);
        load.disabled = false;
      }
    }, 'link-button');
    box.append(load, note);
    return box;
  }

  async function showTrace() {
    const trace = await request(`${base}/trace`);
    const {summary} = trace;
    const head = element('div', undefined, 'chips');
    head.append(chip('轮次', evalCount(summary.turns)),
      chip('调用工具', evalCount(Object.values(summary.tools).reduce((a, b) => a + b, 0))),
      chip('出错', evalCount(summary.errors), summary.errors ? 'chip-warn' : ''),
      chip('输入 token', evalCount(summary.total_input_tokens)),
      chip('普通输入', evalCount(summary.input_tokens)), chip('缓存读取', evalCount(summary.cached_tokens)),
      chip('缓存写入', evalCount(summary.cache_write_tokens)),
      chip('输出 token', evalCount(summary.output_tokens)), chip('用时', evalDuration(summary.seconds)));
    const nodes = [head];
    if (summary.failed !== false || trace.readback?.clipped) nodes.push(exitInfo(`${base}/terminal`));
    if (summary.ases) nodes.push(element('p', executionStats(summary.ases, summary.failed), 'note'));
    if (trace.source_steps?.length) {
      const path = element('details');
      path.append(element('summary', '查看导航路径和取回明细'));
      if (summary.failed) path.append(element('p', '程序异常结束，无法核对最终答案引用了哪些内容。', 'note'));
      for (const {step, expansion, retrieval} of trace.source_steps) {
        const details = [`第 ${step + 1} 步`];
        if (expansion) details.push(`第 ${expansion.depth} 层 ${expansion.node}`, summary.failed ? '已展开' : expansion.used ? '有证据' : '没用上');
        if (retrieval) details.push(retrieval.address, `${retrieval.tokens} token`, summary.failed ? '已取回' : retrieval.hit ? '命中' : '未命中');
        path.append(element('p', details.join(' · '), 'note'));
      }
      nodes.push(path);
    }
    if (trace.readback?.clipped) nodes.push(element('p', '这里只预览日志开头。可点「查看程序退出信息」单独核对日志末尾。', 'eval-notice'));
    const enabled = summary.ases?.abilities;
    if (enabled || Object.keys(summary.abilities ?? {}).length) {
      const used = element('div', undefined, 'chips');
      used.append(element('span', '用到的能力', 'note'));
      for (const id of abilityIds) {
        const count = summary.abilities?.[id] ?? 0;
        if (enabled && !enabled.includes(id)) used.append(chip(abilityName(id), '关', 'chip-off'));
        else used.append(chip(abilityName(id), count ? `${count} 次` : '没用上', count ? 'chip-on' : 'chip-off'));
      }
      nodes.push(used);
    }
    const list = element('ol', undefined, 'events');
    let previous = 0;
    for (const event of trace.events) {
      if (event.n > previous + 1) list.append(element('li', `中间省略了 ${event.n - previous - 1} 步，完整内容在「全部文件」里。`, 'event note'));
      previous = event.n;
      list.append(eventNode(event));
    }
    const choices = [['all', `全部 ${trace.events_total} 步`], ['ability', '只看 ASES 的能力'], ['error', '只看出错的']];
    const filter = element('div', undefined, 'segmented');
    for (const [value, label] of choices) {
      const option = element('label');
      const radio = element('input');
      Object.assign(radio, {type: 'radio', name: 'event-filter', value, checked: value === 'all'});
      radio.addEventListener('change', () => {
        let left = 0;
        for (const node of list.querySelectorAll('.event')) {
          node.hidden = value === 'ability' ? !node.dataset.ability : value === 'error' ? node.dataset.error !== 'true' : false;
          left += !node.hidden;
        }
        none.hidden = left > 0;
      });
      option.append(radio, label);
      filter.append(option);
    }
    const none = element('p', '没有这样的步骤。', 'note');
    none.hidden = true;
    nodes.push(filter, list, none);
    return nodes;
  }

  async function content(path) {
    const file = await request(path);
    if (file.clipped) file.note = element('p', `${file.bytes == null ? '' : `文件有 ${size(file.bytes)}，`}只显示开头一部分。`, 'note');
    return file;
  }

  const artifact = kind => files.artifacts.filter(row => !row.historical).findLast(row => row.kind === kind);

  async function showPatch() {
    const row = artifact('patch');
    if (!row) return [element('p', files.issues.artifacts ?? '没有代码改动。可能这道题没改任何文件，也可能平台还没写入，过一两分钟再看。', 'note')];
    const path = `${base}/artifacts/${row.id}`;
    const file = await content(path);
    const pre = element('pre', undefined, 'diff');
    for (const line of file.text.split('\n')) {
      const kind = /^(diff |index |\+\+\+|---)/.test(line) ? 'meta' : line.startsWith('@@') ? 'hunk' : line.startsWith('+') ? 'add' : line.startsWith('-') ? 'del' : '';
      pre.append(element('span', line + '\n', kind && `diff-${kind}`));
    }
    const head = element('div', undefined, 'chips');
    head.append(chip('增加', `${pre.querySelectorAll('.diff-add').length} 行`), chip('删除', `${pre.querySelectorAll('.diff-del').length} 行`), download(path));
    return [head, file.note, pre].filter(Boolean);
  }

  async function showGrading() {
    const nodes = [];
    if (files.issues.tests) nodes.push(element('p', `没读到逐条测试结果：${files.issues.tests}`, 'eval-notice'));
    if (files.tests?.length) {
      const rank = row => row.passed === false ? 0 : row.passed ? 2 : 1;
      const failed = files.tests.filter(row => row.passed === false).length;
      const head = element('div', undefined, 'chips');
      head.append(chip('测试', `${files.tests.length} 条`), chip('没通过', `${failed} 条`, failed ? 'chip-warn' : ''));
      const list = element('ul', undefined, 'tests');
      for (const row of [...files.tests].sort((a, b) => rank(a) - rank(b)).slice(0, 300)) {
        const item = element('li');
        item.append(row.passed === false ? evalPill('bad', '✗ 没通过') : row.passed ? evalPill('good', '✓ 通过') : evalPill('idle', row.status ?? '—'),
          element('code', row.name ?? '—'));
        list.append(item);
      }
      nodes.push(head, list);
      if (files.tests.length > 300) nodes.push(element('p', '只列出前 300 条。', 'note'));
    }
    for (const kind of ['grade', 'test_stdout']) {
      const row = artifact(kind);
      if (!row) continue;
      const path = `${base}/artifacts/${row.id}`;
      const file = await content(path);
      let text = file.text;
      try { text = JSON.stringify(JSON.parse(text), null, 2); } catch { /* plain text */ }
      const head = element('div', undefined, 'chips');
      head.append(element('strong', fileNames[kind]), download(path));
      nodes.push(...[head, file.note, element('pre', text)].filter(Boolean));
    }
    if (!nodes.length) nodes.push(element('p', '平台没有判题记录。没改任何文件的题，平台不会判题。', 'note'));
    return nodes;
  }

  async function showFiles() {
    const rows = [
      ...files.artifacts.map(row => ({...named(row.kind, row.name), path: `${base}/artifacts/${row.id}`, bytes: row.bytes, old: row.historical})),
      ...files.model_io.map(name => ({...named(name), label: '和模型的对话', path: `${base}/model-io/${encodeURIComponent(name)}`})),
      {label: '每次模型请求的原文', file: 'rounds', path: `${base}/rounds`},
      {label: '平台运行日志', file: '这一轮所有题共用', path: `${base.slice(0, base.indexOf('/attempts/'))}/log`},
    ];
    const list = element('ul', undefined, 'files');
    for (const row of rows) {
      const item = element('li');
      const title = element('div');
      title.append(element('strong', row.label), element('small', [row.file !== row.label && row.file, size(row.bytes), row.old && '旧的'].filter(Boolean).join(' · ')));
      const view = button('查看', async () => {
        const old = item.querySelector('.file-view');
        if (old) { old.remove(); view.textContent = '查看'; return; }
        view.textContent = '收起';
        const holder = element('div', '正在读取…', 'file-view');
        item.append(holder);
        try {
          const file = await content(row.path);
          let text = file.text;
          try { if (!file.clipped) text = JSON.stringify(JSON.parse(text), null, 2); } catch { /* plain text */ }
          holder.replaceChildren(...[file.note, element('pre', text || '（空）')].filter(Boolean));
        } catch (error) {
          holder.replaceChildren(element('p', launchErrorText(error), 'eval-notice'));
        }
      });
      const actions = element('div', undefined, 'file-actions');
      actions.append(view, download(row.path));
      item.append(title, actions);
      list.append(item);
    }
    const issues = ['artifacts', 'model_io'].filter(key => files.issues[key]).map(key => element('p', files.issues[key], 'eval-notice'));
    return [...issues, list];
  }

  const views = [['trace', '过程', showTrace], ['patch', '改动', showPatch], ['grading', '判题', showGrading], ['files', '全部文件', showFiles]];

  async function select(id) {
    const turn = ++ticket;
    for (const tab of tabs.children) {
      tab.setAttribute('aria-selected', String(tab.dataset.view === id));
      tab.tabIndex = tab.dataset.view === id ? 0 : -1;
    }
    wait();
    try {
      if (id !== 'trace' && !files) {
        const read = await request(base);
        if (turn !== ticket) return;
        files = read;
      }
      const nodes = await views.find(([view]) => view === id)[2]();
      if (turn === ticket) body.replaceChildren(...nodes);
    } catch (error) {
      if (turn !== ticket) return;
      const retry = button('再读一次', () => { files = undefined; select(id); });
      body.replaceChildren(element('p', launchErrorText(error), 'eval-notice'), retry);
    }
    if (turn === ticket) body.scrollTop = 0;
  }

  function show(context, title, pill, views) {
    byId('eval-drawer-context').textContent = context;
    byId('eval-drawer-title').textContent = title;
    const status = byId('eval-drawer-status');
    status.hidden = !pill;
    if (pill) {
      status.className = `pill pill-${pill.tone}`;
      status.textContent = `${pill.mark} ${pill.text}`;
    }
    tabs.hidden = !views;
    if (!drawer.open) drawer.showModal();
  }

  tabs.append(...views.map(([id, label]) => {
    const tab = button(label, () => select(id));
    tab.setAttribute('role', 'tab');
    tab.dataset.view = id;
    return tab;
  }));
  tabs.addEventListener('keydown', event => {
    const step = {ArrowRight: 1, ArrowLeft: -1}[event.key];
    if (!step) return;
    const list = [...tabs.children];
    const next = list[(list.indexOf(document.activeElement) + step + list.length) % list.length];
    next.focus();
    select(next.dataset.view);
  });
  drawer.addEventListener('click', event => { if (event.target === drawer) drawer.close(); });
  drawer.addEventListener('close', () => { ticket++; body.replaceChildren(); });

  return {
    open(job, round, row) {
      base = `/api/eval/jobs/${job.id}/${round.rep}/attempts/${encodeURIComponent(row.id)}`;
      files = undefined;
      const failed = row.execution_failed || (Number.isInteger(row.agent_exit) && row.agent_exit !== 0);
      const outcome = failed ? {tone: 'warn', mark: '!', text: '执行异常'} : evalOutcome(row);
      show([job.spec.eval_set, job.rounds.length > 1 && `第 ${round.repeat_index ?? round.rep} 轮`].filter(Boolean).join(' · '), evalTaskName(row), outcome, true);
      select(row.no_trace ? 'files' : 'trace');
    },
    async openLog(job, round) {
      const turn = ++ticket;
      const path = `/api/eval/jobs/${job.id}/${round.rep}/log`;
      show(`${job.spec.eval_set} · 第 ${round.repeat_index ?? round.rep} 轮`, '平台运行日志', null, false);
      wait();
      try {
        const file = await content(path);
        const empty = file.text.split('\n').every(line => ['', '(no log)',
          'Authorized users only. All activities may be monitored and reported.'].includes(line.trim()));
        const preview = empty ? element('p', '平台还没有返回程序日志。请查看本轮平台事件，确认执行器是否已取到程序。', 'eval-notice')
          : element('pre', file.text);
        if (turn === ticket) body.replaceChildren(...[download(path), file.note, preview].filter(Boolean));
      } catch (error) {
        if (turn === ticket) body.replaceChildren(element('p', launchErrorText(error), 'eval-notice'));
      }
    },
  };
}
