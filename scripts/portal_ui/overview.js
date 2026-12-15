const mainGroups = ['C', 'B', 'B0'];
const referenceGroups = ['A', 'C1'];
const legacyGroups = ['Cv1', 'C1v1'];

function buildMeter(value, maximum, description, mark = null) {
  const meter = element('div', undefined, 'compare-meter');
  meter.setAttribute('role', 'meter');
  meter.setAttribute('aria-label', description);
  meter.setAttribute('aria-valuemin', '0');
  setMeterValue(meter, value, maximum);
  if (mark !== null) {
    const tick = element('span', undefined, 'meter-marker');
    tick.setAttribute('aria-hidden', 'true');
    tick.style.left = Math.min(100, mark / maxForMeter(maximum) * 100) + '%';
    meter.append(tick);
  }
  return meter;
}

function maxForMeter(maximum) {
  return maximum || 1;
}

function setMeterValue(meter, value, maximum, text) {
  const limit = maxForMeter(maximum);
  meter.style.setProperty('--fill', Math.min(100, value / limit * 100) + '%');
  meter.setAttribute('aria-valuemax', limit);
  meter.setAttribute('aria-valuenow', Math.min(value, limit));
  meter.setAttribute('aria-valuetext', text ?? number.format(value));
}

function windowScale(round) {
  const section = byId('window-scale');
  section.hidden = !round;
  if (!round) return;
  const {small, big, b0_prompt_tokens: measured, repo_tokens: estimated} = round;
  const size = measured ?? estimated;
  const ceiling = Math.max(small, big, size || 0);
  const titles = ['小窗口上限', '大窗口上限', '仓库大小'];
  const bars = [small, big, size].map((value, index) => {
    const row = element('div', undefined, 'scale-row');
    const amount = value == null ? '没有大小记录'
      : index === 2 ? `约 ${tokenSize(Math.round(value / 1000) * 1000 || value)} token`
        : tokenSize(value) + ' token';
    row.append(element('span', titles[index], 'scale-label'));
    if (value != null) row.append(buildMeter(value, ceiling, titles[index]));
    else row.append(element('span', undefined, 'scale-unknown'));
    const label = element('strong', amount, 'scale-value');
    if (value != null) label.title = number.format(value) + ' token';
    row.append(label);
    return row;
  });
  byId('scale-bars').replaceChildren(...bars);

  let caption = '没有记录完整仓库的输入量。';
  if (size != null) {
    const source = measured != null ? `“${groupName('B0')}”把源码和问题一次发给模型。这里的仓库大小按这次输入估算，包含题目。` : '仓库大小为估算值。';
    const fraction = small * 3 < size ? '不到三分之一'
      : small * 2 < size ? '不到一半' : `约 ${decimals(small / size * 100, 0)}%`;
    const comparison = size <= small ? '两个窗口都能一次装下整个仓库。'
      : size <= big ? `大窗口一次能读完，${groupName('C')} 每次只能看到${fraction}。`
        : '整个仓库比两个窗口都大，需要分次阅读。';
    caption = comparison + source;
  }
  byId('scale-caption').textContent = caption;
}

const rateText = rate => decimals(rate * 100, 0) + '%';
const scored = outcome => outcome?.rate != null;
const roughTokens = value => value >= 1e6 ? decimals(value / 1e6, 2) + 'M'
  : value >= 1000 ? decimals(value / 1000, 0) + 'K' : decimals(value, 0);
const successText = outcome => `做对 ${outcome.successes} / ${outcome.runs} 题（${rateText(outcome.rate)}）`;

function overviewSentence(groups) {
  const first = groups.find(group => group.group === 'C');
  const other = groups.find(group => group.group === 'B' && scored(group.outcome))
    ?? groups.find(group => group.group === 'B0' && scored(group.outcome));
  if (!scored(first?.outcome)) return '';
  const name = groupName(first.group);
  const parts = [`${name} ${successText(first.outcome)}`];
  if (other) {
    const opponent = groupName(other.group);
    parts.push(`${opponent} ${successText(other.outcome)}`);
    if (first.mean_usd != null && other.mean_usd > 0) {
      parts.push(`${name} 每题平均花费 $${first.mean_usd.toFixed(4)}，${opponent} 为 $${other.mean_usd.toFixed(4)}`);
    }
  }
  const usage = first.usage;
  if (usage.maximum > 0 && first.token_runs === first.valid_runs
      && !usage.over_window_rows && !usage.unknown_rows && !usage.unmetered_calls) {
    parts.push(`${name} 每次调用均未超过 ${tokenSize(first.window)} token`);
  }
  return parts.join('。') + '。';
}

const verdictWords = {
  'non-inferior': '通过率差达到预设标准',
  inferior: '通过率差低于预设标准',
  inconclusive: '结果还不足以判断哪边更好',
  'insufficient pairs': '共同作答的题太少，暂不下结论',
  uninformative: '两组都得满分或都得零分，无法判断差异',
};

function overviewVerdicts(comparisons) {
  const root = byId('overview-verdicts');
  const pp = value => new Intl.NumberFormat('zh-CN', {
    minimumFractionDigits: 1, maximumFractionDigits: 1, signDisplay: 'always',
  }).format(value * 100);
  const statements = comparisons.filter(comp => comp.pairs && mainGroups.includes(comp.second)).map(comp => {
    const text = verdictWords[comp.verdict];
    const flat = comp.verdict === 'uninformative';
    const difference = comp.delta == null || flat ? '' : `ASES 通过率减去该组为 ${pp(comp.delta)} 个百分点`;
    const interval = comp.ci && !flat ? `95% 区间 ${pp(comp.ci[0])} 到 ${pp(comp.ci[1])}` : '';
    const stats = [difference, interval].filter(Boolean).join('，');
    const row = element('p');
    row.append('与 ', namedLabel('groups', comp.second),
               ` 共同作答 ${comp.pairs} 题。${stats ? stats + '。' : ''}${text}。`);
    return row;
  });
  root.hidden = !statements.length;
  root.replaceChildren(...statements);
}

function overviewCard(group, types, round) {
  const article = element('article', undefined, 'card overview-card group-card');
  article.dataset.group = group.group;
  const title = element('h4');
  title.append(namedLabel('groups', group.group));
  article.append(title, element('p', windowPhrase(group.window), 'group-role'),
                 element('p', glossary.groups[group.group].portal_line ?? glossary.groups[group.group].one_line, 'method-description'));

  const outcome = element('div', undefined, 'overview-effect');
  outcome.append(element('h5', round.mode ? '测试结果' : '答题结果'));
  if (scored(group.outcome)) {
    outcome.append(element('p', round.mode ? runStatus[group.status][1] : successText(group.outcome)),
                   buildMeter(group.outcome.rate, 1, '成功率'));
    outcome.lastChild.setAttribute('aria-valuetext', rateText(group.outcome.rate));
  } else {
    outcome.append(quiet(group.status === 'ungraded' ? runStatus.ungraded[1] : '没有可用评分'));
  }
  if (types.length && !round.mode) {
    const table = element('table', undefined, 'type-counts');
    table.setAttribute('aria-label', '各题型做对多少题');
    const body = table.createTBody();
    for (const type of types) {
      const row = body.insertRow();
      const name = element('th');
      name.scope = 'row';
      name.append(namedLabel('task_types', type));
      const score = group.per_type[type];
      row.append(name);
      row.insertCell().textContent = score?.runs ? `${score.successes} / ${score.runs}` : '未参与';
    }
    outcome.append(table);
  }
  article.append(outcome);

  const {maximum, unmetered_calls: unmetered, unknown_rows: unknown} = group.usage;
  const measured = maximum == null ? '—' : number.format(maximum) + ' token';
  const resources = element('div', undefined, 'overview-resources');
  const stats = element('dl', undefined, 'overview-stats');
  const entry = (name, value) => {
    const row = element('div');
    row.append(element('dt', name), element('dd', value));
    return row;
  };
  const peak = entry('单次最大用量', measured);
  if (maximum != null) {
    const meter = buildMeter(maximum, group.window, '单次用量与本组窗口上限', round.small);
    meter.setAttribute('aria-valuetext', measured + ' / ' + windowPhrase(group.window));
    meter.classList.toggle('over', maximum > group.window);
    peak.lastChild.append(meter);
  }
  const total = entry(round.mode ? '总用量' : '每题平均总用量', group.mean_tokens == null ? '—' : '约 ' + roughTokens(group.mean_tokens) + ' token');
  if (group.token_runs < group.valid_runs) {
    total.lastChild.append(element('small', `用量完整的运行 ${group.token_runs} / ${group.valid_runs}`));
  }
  if (unmetered || unknown) peak.lastChild.append(element('small', '有些调用缺少用量记录'));
  stats.append(total, peak, entry(round.mode ? '调用次数' : '平均调用次数', group.mean_calls == null ? '—' : decimals(group.mean_calls)),
               entry(round.mode ? '费用' : '每题平均费用', money(group.mean_usd)),
               entry(round.mode ? '耗时' : '每题平均耗时', group.mean_seconds == null ? '—' : decimals(group.mean_seconds) + ' 秒'));
  resources.append(element('h5', '用量、费用与时间'), stats);
  article.append(resources);
  return article;
}

function launchedOverview(job) {
  const type = taskType(job.mode);
  const groups = job.groups.map(run => {
    const rate = typeof run.success === 'boolean' ? Number(run.success) : null;
    const outcome = {runs: rate === null ? 0 : 1, successes: rate ?? 0, rate};
    return {
      group: run.group, status: run.status, window: run.window, outcome, per_type: {[type]: outcome},
      mean_usd: run.usd, mean_seconds: run.seconds, mean_calls: run.calls,
      mean_tokens: run.total_tokens, token_runs: Number(run.total_tokens != null), valid_runs: 1,
      usage: {maximum: run.max_delivered, unmetered_calls: run.unmetered,
              unknown_rows: Number(run.window_compliant == null),
              over_window_rows: Number(run.window_compliant === false)},
    };
  });
  return {...job, groups, task_types: [type], comparisons: []};
}

function renderGroups(root, codes, groups, render) {
  const items = codes.flatMap(code => groups.filter(group => group.group === code));
  const list = root.matches('details') ? root.querySelector('.comparison-groups') : root;
  root.hidden = !items.length;
  list.replaceChildren(...items.map(render));
}

function drawOverview(round, old) {
  windowScale(round);
  byId('round-overview').hidden = !round;
  if (!round) return;
  const groups = round.groups;
  byId('legacy-field').hidden = !groups.some(group => legacyGroups.includes(group.group));
  byId('overview-meter-note').hidden = !groups.length || Boolean(round.mode);
  const summary = byId('overview-summary');
  summary.textContent = round.mode ? '' : overviewSentence(groups);
  summary.hidden = !summary.textContent;
  overviewVerdicts(round.comparisons);
  const render = group => overviewCard(group, round.task_types, round);
  const primary = byId('overview-groups');
  renderGroups(primary, mainGroups, groups, render);
  if (!groups.length) {
    primary.hidden = false;
    primary.append(quiet());
  }
  renderGroups(byId('overview-extra'), referenceGroups, groups, render);
  renderGroups(byId('overview-legacy'), legacyGroups, old ? groups : [], render);
}
