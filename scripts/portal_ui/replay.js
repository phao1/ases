const callStates = {delivered: '成功交付', rejected: '超窗拒绝', error: '错误', unmetered: '未计量'};
const callerNames = {
  o: '编排器', e: '区域专家', i: '索引', l: '审计结果汇总',
  a: '单个助手', b: groupName('B0'), '?': '其他调用',
};
const nanosPerDollar = 1000000000;

function mountCallLegends() {
  const fallback = {
    delivered: '模型的回答成功交给发起请求的一方。',
    error: '这次请求出了错，发起请求的一方没有收到模型的回答。',
  };
  for (const legend of document.querySelectorAll('.call-key')) {
    const marks = Object.entries(callStates).map(([key, name]) => {
      const item = element('span');
      const label = element('span', name, 'call-key-term');
      label.tabIndex = 0;
      label.dataset.value = name;
      label.dataset.label = glossary.terms[name] ?? fallback[key] + glossary.terms['调用'];
      item.append(element('i', undefined, 'key-' + key), label);
      return item;
    });
    legend.prepend(...marks);
  }
}

function callTable(run) {
  const details = element('details', undefined, 'call-records');
  details.append(element('summary', '逐次调用记录'));
  const scroll = element('div', undefined, 'call-table');
  const table = element('table');
  const head = table.createTHead().insertRow();
  for (const label of ['第几次', '输入加输出（token）', '状态']) {
    const th = element('th', label);
    th.scope = 'col';
    head.append(th);
  }
  const body = table.createTBody();
  for (const [index, tokens, state] of run.series) {
    const row = body.insertRow();
    for (const text of [number.format(index), tokens === null ? '—' : number.format(tokens), callStates[state]]) {
      row.insertCell().textContent = text;
    }
  }
  scroll.append(table);
  details.append(scroll);
  return details;
}

function chartNode(run) {
  const chart = new DOMParser().parseFromString(run.chart, 'image/svg+xml').documentElement;
  chart.setAttribute('aria-label', groupName(run.group) + '每次调用的输入加输出');
  return chart;
}

function replayChart(run) {
  if (!run.chart) return {};
  const chart = chartNode(run);
  const paths = new Map();
  const segments = new Map([...chart.querySelectorAll('.call-bar')].map(line => [
    line.classList[1], {points: line.getAttribute('d').match(/M[^M]+/g), offset: 0},
  ]));
  for (const [ordinal, , state] of run.series) {
    const segment = segments.get(state);
    if (segment) paths.set(ordinal, segment.points[segment.offset++]);
  }
  const current = document.createElementNS(chart.namespaceURI, 'path');
  current.setAttribute('class', 'call-current');
  chart.append(current);
  return {chart, highlight(ordinal) { current.setAttribute('d', paths.get(ordinal) || ''); }};
}

function replayLane(run) {
  const card = element('article', undefined, 'card group-card replay-lane');
  card.dataset.group = run.group;
  const title = element('h4');
  title.append(namedLabel('groups', run.group));
  card.append(title, element('p', windowPhrase(run.window), 'group-role'));
  const {chart, highlight} = replayChart(run);
  if (!run.series.length) {
    card.append(quiet(run.call_count ? '页面省略了逐次调用记录。' : '没有找到这次运行的调用记录。'));
    return {group: run.group, card, calls: [], update() {}};
  }
  let partial = 0;
  const calls = run.series.map(([index, total, state], position) => {
    partial += total ?? 0;
    const [elapsed = null, caller = null, input = null, hit = null,
           tokens = run.series.length === run.call_count ? partial : null, cost = null] = run.replay?.[position] ?? [];
    const usd = cost === null ? null : cost / nanosPerDollar;
    const output = input == null || total == null ? null : total - input;
    return {index, total, state, elapsed, caller, input, output, hit, tokens, usd};
  });
  const heading = element('p', '', 'replay-call-heading');
  const state = element('p', '', 'replay-call-state');
  const stats = element('dl', undefined, 'run-stats');
  const values = ['输入 token', '输出 token', '缓存命中'].map(label => {
    const row = element('div');
    const value = element('dd', '—');
    row.append(element('dt', label), value);
    stats.append(row);
    return value;
  });
  const tokens = element('p');
  const spend = element('p');
  const maxTokens = calls.at(-1).tokens || 0;
  const maxCost = Math.max(run.usd || 0, calls.at(-1).usd || 0);
  const tokenMeter = buildMeter(0, maxTokens, '累计 token');
  const spendMeter = buildMeter(0, maxCost, '累计费用');
  const totals = element('div', undefined, 'replay-totals');
  totals.append(tokens, tokenMeter, spend, spendMeter);
  card.append(heading, state, stats, totals);
  if (chart) card.append(chart);
  card.append(callTable(run));
  if (calls.length < run.call_count) {
    const totalsNote = run.replay?.length ? '，累计值包含省略的调用' : '';
    card.append(quiet(`回放保留了 ${calls.length} / ${run.call_count} 次调用${totalsNote}。`));
  }
  if (!run.replay?.length) {
    card.append(quiet('旧记录只保留了输入加输出的合计。'));
  } else if (run.unmetered) {
    card.append(quiet('累计 token 只包含已记录的用量。'));
  }

  function update(call, synchronizedAt, byTime, scale) {
    let who;
    if (call?.caller?.startsWith('w')) who = `修改工人 Pi（第 ${call.caller.slice(1)} 位）`;
    else if (call?.caller) who = callerNames[call.caller];
    else who = run.group === 'B0' ? callerNames.b : ['A', 'B'].includes(run.group) ? callerNames.a : '没有角色记录';
    heading.textContent = call ? `第 ${call.index} 次调用 · ${who}`
      : byTime && calls[0].elapsed === null ? '没有可用于同步的时间' : '还没有调用';
    const at = call?.elapsed == null ? '' : ` · 经过 ${decimals(call.elapsed / 1000, 3)} 秒`;
    const skipped = call && !byTime && call.index !== synchronizedAt;
    const nearby = skipped ? (synchronizedAt > run.call_count ? ' · 已播完' : ' · 显示上一条保留的记录') : '';
    state.textContent = call ? callStates[call.state] + at + nearby : '';
    values[0].textContent = call?.input == null ? '—' : number.format(call.input);
    values[1].textContent = call?.output == null ? '—' : number.format(call.output);
    values[2].textContent = call?.hit == null ? '—' : call.hit ? '有' : '无';
    if (call?.total != null && call.input == null) state.textContent += ` · 输入加输出 ${number.format(call.total)} token`;
    const used = call ? call.tokens : heading.textContent === '还没有调用' ? 0 : null;
    const cost = call ? call.usd : used === 0 ? 0 : null;
    tokens.textContent = '累计 token ' + (used == null ? '—' : number.format(used));
    spend.textContent = '累计费用 ' + money(cost);
    tokenMeter.hidden = used == null;
    spendMeter.hidden = cost == null;
    if (used != null) setMeterValue(tokenMeter, used, scale.tokens);
    if (cost != null) setMeterValue(spendMeter, cost, scale.usd, money(cost));
    highlight?.(call?.index);
  }
  return {group: run.group, card, calls, update, maxTokens, maxCost};
}

function mountReplay() {
  const slider = byId('replay-slider');
  const mode = byId('replay-mode');
  const next = byId('replay-next');
  const previous = byId('replay-previous');
  const play = byId('replay-play');
  const root = byId('replay-groups');
  const extras = byId('replay-extra');
  let lanes = [], positions = [], byTime = false, timer, scale;
  const positionOf = call => byTime ? call.elapsed : call.index;

  function stop() {
    clearInterval(timer);
    timer = undefined;
    play.textContent = '自动播放';
  }

  function show(value) {
    slider.value = value;
    const text = byTime ? `经过 ${decimals(value / 1000, 3)} 秒` : `第 ${value} 次调用`;
    byId('replay-position').textContent = text;
    slider.setAttribute('aria-valuetext', text);
    previous.disabled = value <= positions[0];
    next.disabled = value >= positions.at(-1);
    for (const lane of lanes) {
      const call = lane.calls.findLast(entry => positionOf(entry) != null && positionOf(entry) <= value);
      lane.update(call, value, byTime, scale);
    }
  }

  function configure(keepPosition = false) {
    const current = slider.valueAsNumber;
    stop();
    const active = lanes.filter(lane => extras.open || !referenceGroups.includes(lane.group));
    const calls = active.flatMap(lane => lane.calls);
    scale = {tokens: Math.max(0, ...active.map(lane => lane.maxTokens || 0)),
             usd: Math.max(0, ...active.map(lane => lane.maxCost || 0))};
    mode.querySelector('[value="time"]').disabled = !calls.some(call => call.elapsed !== null);
    if (mode.selectedOptions[0].disabled) mode.value = 'index';
    keepPosition &&= byTime === (mode.value === 'time');
    byTime = mode.value === 'time';
    positions = [...new Set(calls.map(positionOf).filter(value => value != null))].sort((a, b) => a - b);
    if (byTime && positions[0] > 0) positions.unshift(0);
    byId('replay-player').hidden = !positions.length;
    byId('replay-time-note').hidden = !byTime;
    if (!positions.length) return;
    slider.min = positions[0];
    slider.max = positions.at(-1);
    slider.disabled = play.disabled = positions.length < 2;
    show(keepPosition ? Math.max(positions[0], Math.min(current, positions.at(-1))) : positions[0]);
  }

  function step(direction) {
    const value = slider.valueAsNumber;
    const target = direction > 0 ? positions.find(point => point > value) : positions.findLast(point => point < value);
    if (target === undefined) stop();
    else show(target);
  }

  previous.addEventListener('click', () => { stop(); step(-1); });
  next.addEventListener('click', () => { stop(); step(1); });
  slider.addEventListener('input', () => { stop(); show(slider.valueAsNumber); });
  mode.addEventListener('change', () => configure());
  play.addEventListener('click', () => {
    if (timer !== undefined) { stop(); return; }
    if (next.disabled) show(positions[0]);
    play.textContent = '暂停';
    timer = setInterval(() => {
      step(1);
      if (next.disabled) stop();
    }, 850);
  });
  document.addEventListener('portal:tab', event => { if (event.detail !== 'comparison') stop(); });
  document.addEventListener('visibilitychange', () => { if (document.hidden) stop(); });
  extras.addEventListener('toggle', () => configure(true));

  function draw(runs) {
    stop();
    lanes = runs.map(replayLane);
    renderGroups(root, mainGroups, lanes, lane => lane.card);
    renderGroups(extras, referenceGroups, lanes, lane => lane.card);
    renderGroups(byId('replay-legacy'), legacyGroups, lanes, lane => lane.card);
    configure();
  }
  return {draw, stop};
}
