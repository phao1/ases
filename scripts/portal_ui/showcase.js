const showcase = snapshot.showcase;
const showcaseCopy = showcase.copy;
const showcaseLabels = showcaseCopy.labels;
const showcaseTechniques = new Map(content.techniques.map(item => [item.id, item]));
const showcaseFormat = (text, values) => text.replace(/\{(\w+)\}/g, (_, key) => values[key] ?? '—');
const showcaseAction = action => showcaseCopy.actions[action] ?? showcaseCopy.actions.other;
const showcaseNumber = value => value == null ? '—' : number.format(value);
const showcaseStep = step => showcaseFormat(showcaseLabels.step, {step});
const showcaseOutcome = value => typeof value === 'string' ? value : JSON.stringify(value ?? null);
const showcaseStatus = value => showcaseLabels[value == null ? 'unknown' : value ? 'passed' : 'failed'];

function showcaseBadge(kind) {
  return element('span', showcaseCopy.provenance[kind], `showcase-badge ${kind}`);
}

function showcaseResult(value) {
  return element('span', showcaseStatus(value), `run-status ${value == null ? 'infra' : value ? 'pass' : 'fail'}`);
}

function showcaseChips(ids) {
  const chips = element('div', undefined, 'showcase-chips');
  if (!ids.length) return chips;
  chips.setAttribute('role', 'group');
  chips.setAttribute('aria-label', showcaseLabels.techniques);
  for (const id of ids) {
    const item = showcaseTechniques.get(id);
    const label = item.role === 'foundation' ? `${item.title} · ${showcaseCopy.drawer.support}` : item.title;
    const chip = element('button', label);
    chip.type = 'button';
    chip.dataset.technique = id;
    chip.setAttribute('aria-haspopup', 'dialog');
    chips.append(chip);
  }
  return chips;
}

function showcaseList(values, className) {
  const list = element('ul', undefined, className);
  for (const value of values) {
    const row = element('li');
    row.append(value);
    list.append(row);
  }
  return list;
}

function showcaseAnchor(node, id) {
  node.dataset.showcaseAnchor = id;
  node.tabIndex = -1;
  return node;
}

function showcaseFunnel(run, text) {
  const section = element('section', undefined, 'showcase-funnel');
  const heading = element('h5', text.funnel);
  heading.id = 'showcase-funnel-title';
  const scroll = element('div', undefined, 'table-scroll');
  scroll.tabIndex = 0;
  scroll.setAttribute('role', 'region');
  scroll.setAttribute('aria-labelledby', heading.id);
  const table = element('table');
  const head = table.createTHead().insertRow();
  const stages = ['s1', 's2', 's3', 's4'];
  for (const label of [text.item, ...stages.map(key => text.stages[key]), text.stages.loss]) {
    const th = element('th', label);
    th.scope = 'col';
    head.append(th);
  }
  const body = table.createTBody();
  for (const item of run.funnel) {
    const row = body.insertRow();
    const label = element('th');
    label.scope = 'row';
    label.append(element('code', item.item));
    row.append(label);
    for (const key of stages) {
      const value = item[key];
      const cell = row.insertCell();
      cell.textContent = value == null ? '—' : value ? '✓' : '✗';
      cell.dataset.stage = value == null ? 'unknown' : value ? 'yes' : 'no';
    }
    row.insertCell().textContent = item.loss ? text.losses[item.loss] : text.found;
  }
  scroll.append(table);
  section.append(heading, element('p', text.funnel_note, 'note'), scroll);
  if (run.extras.length) section.append(element('h5', text.extras),
    showcaseList(run.extras.map(item => element('code', item)), 'showcase-list'));
  return section;
}

function showcaseAudit(body, data, target = {}) {
  const text = showcaseCopy.cases.audit;
  body.append(element('p', showcaseFormat(data.repo_tokens ? text.scope : text.window_only, {
    repo: showcaseNumber(data.repo_tokens), window: showcaseNumber(data.window),
  }), 'note'));
  const bar = element('div', undefined, 'showcase-toolbar');
  const picker = element('label', showcaseLabels.group);
  const groups = element('select');
  for (const item of data.runs) {
    const option = element('option', groupName(item.group));
    option.value = item.group;
    groups.append(option);
  }
  picker.append(groups);
  const controls = element('div', undefined, 'replay-buttons');
  const play = button(showcaseLabels.play, () => {
    if (timer) {
      stop();
      return;
    }
    if (position === run.steps.length) seek(0);
    timer = setInterval(() => {
      if (byId('detail-panel').open || position >= run.steps.length) stop();
      else seek(position + 1);
    }, 950);
    play.textContent = showcaseLabels.pause;
  });
  const next = button(showcaseLabels.next, () => { stop(); seek(position + 1); });
  const reset = button(showcaseLabels.reset, () => { stop(); seek(0); });
  controls.append(play, next, reset);
  bar.append(picker, controls);
  const timeline = element('label', showcaseLabels.progress, 'replay-range');
  const slider = element('input');
  slider.type = 'range';
  slider.min = 0;
  slider.step = 1;
  slider.addEventListener('input', () => { stop(); seek(Number(slider.value)); });
  timeline.append(slider);
  const split = element('div', undefined, 'showcase-split');
  const map = element('section', undefined, 'card showcase-map');
  const grid = element('div', undefined, 'showcase-region-grid');
  grid.setAttribute('role', 'group');
  grid.setAttribute('aria-label', text.map);
  const legend = element('ul', undefined, 'showcase-legend');
  for (const key of ['asked', 'read', 'current']) {
    const item = element('li');
    item.dataset.seen = key;
    item.append(element('i'), text[key]);
    legend.append(item);
  }
  const regionDetail = element('div', undefined, 'showcase-region-detail');
  map.append(element('h5', text.map), element('p', text.legend, 'note'), legend, grid, regionDetail);
  const side = showcaseAnchor(element('aside', undefined, 'card showcase-step'), 'active-step');
  const progress = element('p', '', 'showcase-step-number');
  progress.setAttribute('aria-live', 'polite');
  const current = element('div', undefined, 'showcase-current');
  const peak = element('p', '', 'note');
  side.append(progress, current, peak);
  split.append(map, side);
  const ending = element('div', undefined, 'showcase-ending');
  body.append(bar, timeline, split, ending);
  const maxSize = Math.max(1, ...data.regions.map(region => region.tokens));
  let run = data.runs[0], position = 0, timer, selected;
  const regionLabel = region => showcaseFormat(text.region, {
    id: region.id, label: region.label, tokens: showcaseNumber(region.tokens), files: showcaseNumber(region.file_count),
  });
  const tiles = data.regions.map(region => {
    const tile = button(undefined, () => { selected = region.id; paintMap(); }, 'showcase-region');
    tile.style.setProperty('--weight', Math.sqrt(region.tokens / maxSize));
    tile.append(element('strong', region.id));
    const dots = element('span', undefined, 'showcase-dots');
    dots.setAttribute('aria-hidden', 'true');
    const items = data.truth.filter(item => item.region === region.id).map(item => {
      const mark = element('span', undefined, 'showcase-dot');
      dots.append(mark);
      return {item, mark};
    });
    tile.append(dots);
    grid.append(tile);
    return {region, tile, items};
  });

  function stop() {
    clearInterval(timer);
    timer = undefined;
    play.textContent = showcaseLabels.play;
  }

  function paintMap() {
    const seenRegions = new Map();
    const seenFiles = new Set();
    const active = run.steps[position - 1];
    const finished = position === run.steps.length;
    const final = new Map(run.funnel.map(item => [item.item, item.s4]));
    for (const step of run.steps.slice(0, position)) {
      for (const file of step.files ?? []) seenFiles.add(file);
      for (const id of step.regions ?? []) {
        if (step.action === 'ask_region' || !seenRegions.has(id)) {
          seenRegions.set(id, step.action === 'ask_region' ? 'asked' : 'read');
        }
      }
    }
    regionDetail.replaceChildren();
    for (const {region, tile, items} of tiles) {
      const seen = seenRegions.get(region.id) ?? 'unseen';
      const isCurrent = active?.regions?.includes(region.id) ?? false;
      tile.dataset.seen = seen;
      tile.classList.toggle('current', isCurrent);
      tile.setAttribute('aria-pressed', String(selected === region.id));
      const title = regionLabel(region);
      tile.title = title;
      const labels = [title, text[seen]];
      if (isCurrent) labels.push(text.current);
      for (const {item, mark} of items) {
        const state = finished ? final.get(item.item) ? 'found' : 'missed' : 'pending';
        mark.textContent = finished ? state === 'found' ? '✓' : '✗' : '';
        mark.dataset.state = state;
        labels.push(`${item.item} · ${text[state]}`);
      }
      tile.setAttribute('aria-label', labels.join(' · '));
      if (selected !== region.id) continue;
      const files = region.files.map(file => {
        const code = element('code', file);
        if (seenFiles.has(file)) {
          code.className = 'showcase-file-seen';
          code.setAttribute('aria-label', `${file} · ${text.read}`);
        }
        if (active?.files?.includes(file)) code.classList.add('showcase-file-current');
        return code;
      });
      regionDetail.append(element('p', title), showcaseList(files, 'showcase-files'));
      if (items.length) regionDetail.append(element('h5', text.region_items), showcaseList(items.map(({item, mark}) => {
        const row = element('span');
        row.append(element('code', item.item), ` · ${text[mark.dataset.state]}`, element('br'),
          element('code', item.address, 'note'));
        return row;
      }), 'showcase-list'));
    }
  }

  function seek(value) {
    position = Math.max(0, Math.min(value, run.steps.length));
    const step = run.steps[position - 1];
    if (position === run.steps.length) stop();
    if (step?.regions?.length) selected = step.regions[0];
    if (!position) selected = undefined;
    slider.value = position;
    slider.setAttribute('aria-valuetext', showcaseFormat(showcaseLabels.position, {step: position, count: run.steps.length}));
    next.disabled = position === run.steps.length;
    reset.disabled = position === 0;
    progress.textContent = step ? `${showcaseStep(step.step)} · ${showcaseAction(step.action)}` : text.map;
    current.replaceChildren();
    ending.replaceChildren();
    if (!step) {
      current.append(element('p', run.has_trace ? text.start : text.missing_trace));
    } else {
      if (step.address) current.append(element('code', step.address));
      if (step.detail) current.append(step.action === 'ask_region' ? element('p', step.detail) : element('code', step.detail));
      if (step.verification) current.append(element('p', text[step.verification], 'case-takeaway'));
      if (step.unresolved) current.append(element('p', text.unresolved, 'note'));
      if (step.files?.length) current.append(element('h5', showcaseLabels.files),
        showcaseList(step.files.map(file => element('code', file)), 'showcase-list'));
      if (run.group === 'C') {
        if (step.prompt == null) current.append(element('p', text.no_usage, 'note'));
        else {
          const used = showcaseFormat(text.prompt, {used: showcaseNumber(step.prompt), window: showcaseNumber(run.window)});
          const meter = element('meter');
          meter.max = run.window;
          meter.value = step.prompt;
          meter.setAttribute('aria-label', used);
          current.append(element('p', used, 'note'), meter);
        }
      }
      if (step.techniques.length) current.append(showcaseChips(step.techniques));
    }
    if (position === run.steps.length) {
      current.append(element('p', showcaseFormat(text.answer_status, {status: showcaseStatus(run.success)})));
      ending.append(showcaseFunnel(run, text));
    }
    paintMap();
  }

  const note = element('p', '', 'note');
  const runId = element('code', '', 'note');
  body.append(note, runId);
  function switchGroup(group, step) {
    stop();
    groups.value = group;
    run = data.runs.find(item => item.group === group);
    slider.max = run.steps.length;
    peak.textContent = run.max_total == null ? '' : showcaseFormat(text.peak, {
      used: showcaseNumber(run.max_total), window: showcaseNumber(run.window),
    });
    note.textContent = text.notes[run.group.toLowerCase()] ?? text.trace_note;
    runId.textContent = showcaseFormat(text.record, {id: run.run_id});
    selected = undefined;
    seek(step == null ? run.steps.length : run.steps.findIndex(item => item.step === step) + 1);
  }
  groups.addEventListener('change', () => switchGroup(groups.value));
  switchGroup(target.group ?? run.group, target.step);
  return stop;
}

function showcaseChain(body, data) {
  const text = showcaseCopy.cases.chain;
  if (data.entry) body.append(element('p', showcaseFormat(text.entry, {
    symbol: data.entry, amount: showcaseNumber(data.input_amount),
  }), 'note'));
  const chain = element('ol', undefined, 'showcase-chain');
  chain.setAttribute('aria-label', text.hops);
  chain.tabIndex = 0;
  const regions = [...new Set(data.hops.map(hop => hop.region))];
  for (const hop of data.hops) {
    const card = showcaseAnchor(element('li', undefined, 'card showcase-hop'), hop.id);
    card.dataset.color = regions.indexOf(hop.region) % 5;
    card.append(element('p', showcaseFormat(text.region, {id: hop.region}), 'showcase-hop-region'),
      element('code', hop.symbol), element('p', hop.step == null ? text.unrecorded : showcaseFormat(text.read_at, hop), 'note'));
    if (hop.effect != null) card.append(element('p', showcaseFormat(text.effect, {effect: showcaseOutcome(hop.effect)})));
    card.append(showcaseChips(hop.techniques));
    chain.append(card);
  }
  body.append(element('h5', text.hops), chain);
  if (data.calculations.length) {
    body.append(element('h5', text.calc));
    for (const calc of data.calculations) {
      const row = showcaseAnchor(element('div', undefined, 'showcase-calculation'), calc.id);
      row.append(element('strong', showcaseStep(calc.step)), element('code', calc.result), showcaseChips(calc.techniques));
      body.append(row);
    }
  }
  body.append(element('p', showcaseFormat(text.result, {
    answer: showcaseOutcome(data.answer), truth: showcaseOutcome(data.truth),
  }), 'case-takeaway'));
  const bars = showcaseAnchor(element('section', undefined, 'card showcase-bars'), data.meter.id);
  const ceiling = Math.max(data.whole.prompt, data.window, ...data.calls);
  bars.append(element('h5', text.tokens), element('p', showcaseFormat(text.token_note, {
    window: showcaseNumber(data.window),
  }), 'note'));
  function addBars(group, values) {
    const lane = element('div', undefined, 'showcase-bar-lane');
    lane.dataset.group = group;
    lane.append(element('h6', groupName(group)));
    for (const [i, used] of values.entries()) {
      const row = element('div', undefined, 'scale-row');
      const meter = element('div', undefined, 'compare-meter');
      meter.setAttribute('aria-hidden', 'true');
      meter.style.setProperty('--fill', `${100 * (used ?? 0) / ceiling}%`);
      const marker = element('i', undefined, 'meter-marker');
      marker.style.left = `${100 * data.window / ceiling}%`;
      meter.append(marker);
      row.append(element('span', showcaseFormat(text.call, {step: i + 1})), meter,
        element('span', `${showcaseNumber(used)} token`, 'scale-value'));
      lane.append(row);
    }
    bars.append(lane);
  }
  addBars('C', data.calls.length ? data.calls : [null]);
  addBars(data.whole.group, [data.whole.prompt]);
  const control = element('p', showcaseFormat(text.control, {
    group: groupName(data.whole.group), status: showcaseStatus(data.whole.success),
    answer: String(data.whole.answer).replace(/^ANSWER=/, ''),
  }), 'note');
  bars.append(control, showcaseChips(data.meter.techniques));
  body.append(bars);
}

function showcaseEdit(body, data) {
  const text = showcaseCopy.cases.edit;
  body.append(element('h5', showcaseFormat(data.replay_complete ? text.order : text.partial_order, {
    count: showcaseNumber(data.files_touched),
  })),
    element('p', text.test_note, 'note'));
  const timeline = element('ol', undefined, 'showcase-edit-timeline');
  for (const step of data.steps) {
    const row = showcaseAnchor(element('li', undefined, 'card showcase-edit-step'), step.id);
    const title = element('h6');
    if (step.phase === 'initial' || step.phase === 'final') title.textContent = text[step.phase];
    else title.textContent = `${showcaseStep(step.step)} · ${showcaseAction(step.action)}`;
    row.append(title);
    if (step.action === 'replace') {
      row.append(element('code', step.file), element('small', text[step.state], 'note'));
      if (step.diff.length) {
        const diff = element('pre', undefined, 'showcase-pre');
        for (const line of step.diff) {
          const code = element('code', `${line}\n`);
          if (line.startsWith('+')) code.className = 'diff-add';
          if (line.startsWith('-')) code.className = 'diff-del';
          diff.append(code);
        }
        row.append(diff);
      }
    } else {
      row.append(showcaseResult(step.ok));
      if (step.failure) row.append(element('code', step.failure));
    }
    row.append(showcaseChips(step.techniques));
    timeline.append(row);
  }
  const grade = element('p', text.grade, 'case-takeaway');
  grade.append(' · ', showcaseResult(data.success));
  body.append(timeline, grade);
  if (data.controls.length) body.append(element('h5', text.controls), showcaseList(data.controls.map(control => {
    const item = element('span', groupName(control.group));
    item.append(' · ', showcaseResult(control.success));
    return item;
  }), 'showcase-list'));
}

function showcaseTree(body, data) {
  const text = showcaseCopy.cases.tree;
  body.append(element('p', text.history, 'note'));
  const split = element('div', undefined, 'showcase-split');
  const [treeStep, mapStep] = data.steps;
  const tree = showcaseAnchor(element('section', undefined, 'card showcase-tree'), treeStep.id);
  const map = showcaseAnchor(element('section', undefined, 'card'), mapStep.id);
  function branch(node) {
    const details = element('details');
    details.append(element('summary', showcaseFormat(text.node, {
      ...node, title: node.id === data.root.id ? text.root : node.title,
      tokens: showcaseNumber(node.tokens), children: showcaseNumber(node.child_count),
    })));
    if (node.previews.length) details.append(showcaseList(node.previews.map(item => element('code', item)), 'showcase-list'));
    details.append(...node.children.map(branch));
    return details;
  }
  const root = branch(data.root);
  root.open = true;
  tree.append(element('h5', text.tree), root, showcaseChips(treeStep.techniques));
  map.append(element('h5', data.map_rebuilt ? text.repo_map : text.approximate));
  if (data.map_tokens != null) map.append(element('p', showcaseFormat(text.map_size, {tokens: showcaseNumber(data.map_tokens)}), 'note'));
  map.append(element('p', text.map_excerpt, 'note'), element('pre', data.repo_map, 'showcase-pre'), showcaseChips(mapStep.techniques));
  split.append(tree, map);
  body.append(split);
}

function showcaseSimulation(body, data) {
  const text = showcaseCopy.cases.simulation;
  body.append(element('p', text.history, 'note'));
  function protocol(version, result) {
    const card = element('div', undefined, 'showcase-protocol');
    const outcome = element('p', text.outcome);
    outcome.append(' · ', element('code', showcaseOutcome(result.outcome)));
    card.append(element('h6', text.versions[version]), outcome, element('strong', text.board));
    if (!result.board?.length) card.append(element('p', result.board == null ? text.no_board : text.empty_board, 'note'));
    else card.append(showcaseList(result.board.map(entry => {
      const contents = element('div');
      contents.append(element('code', entry.id), ` · ${text.statuses[entry.status]}`,
        ` · ${showcaseFormat(text.version, entry)}`, element('p', entry.claim),
        showcaseList(entry.addresses.map(address => element('code', address)), 'showcase-list'));
      return contents;
    }), 'showcase-board'));
    const unseen = result.coverage.filter(item => item.kind === 'unseen');
    if (unseen.length) card.append(element('strong', text.coverage),
      showcaseList(unseen.map(item => element('code', item.address)), 'showcase-list'));
    return card;
  }
  for (const scenario of data.scenarios) {
    const copy = text.scenarios[scenario.id];
    const row = showcaseAnchor(element('article', undefined, 'card showcase-scenario'), scenario.id);
    const columns = element('div', undefined, 'showcase-protocols');
    columns.append(protocol('v1', scenario.v1), protocol('v2', scenario.v2));
    row.append(showcaseBadge('simulated'), element('h5', copy.title), element('p', copy.text, 'note'),
      columns, showcaseChips(scenario.techniques));
    body.append(row);
  }
  if (!data.synthdocs) return;
  const docs = data.synthdocs;
  const identity = element('p', glossary.task_types[docs.type].name, 'note');
  identity.append(' · ', element('code', docs.task));
  const evidence = element('p', text.evidence_item, 'note');
  evidence.append(' · ', element('code', docs.evidence_item));
  body.append(element('h5', text.synthdocs), identity, element('p', text.synthdocs_note, 'note'), evidence);
  const excerpts = element('div', undefined, 'showcase-excerpts');
  for (const step of docs.excerpts) {
    const card = showcaseAnchor(element('article', undefined, 'card'), step.id);
    card.append(showcaseBadge('simulated'), element('h6', text.excerpts[step.id]), element('code', step.address),
      element('pre', step.source, 'showcase-pre'), showcaseChips(step.techniques));
    excerpts.append(card);
  }
  body.append(excerpts, element('h5', text.truth), showcaseList(docs.truth.map(item => {
    const card = element('div', undefined, 'card showcase-doc-truth');
    card.append(showcaseBadge('simulated'), element('code', item.item),
      showcaseList(item.addresses.map(address => element('code', address)), 'showcase-list'));
    return card;
  }), 'showcase-list'));
}

function showcaseTargets(data) {
  const text = showcaseCopy.cases[data.id];
  switch (data.id) {
    case 'audit':
      return data.runs.flatMap(run => run.steps.map(step => ({
        ...step, group: run.group, id: 'active-step',
        label: `${groupName(run.group)} · ${showcaseStep(step.step)} · ${showcaseAction(step.action)}`,
      })));
    case 'chain':
      return [...data.hops.map(hop => ({...hop, label: hop.symbol})),
        ...data.calculations.map(step => ({...step, label: `${showcaseStep(step.step)} · ${showcaseAction('calc')}`})),
        {...data.meter, label: text.tokens}];
    case 'edit':
      return data.steps.map(step => ({...step, label: text[step.phase] ??
        `${showcaseStep(step.step)} · ${step.file ?? showcaseAction(step.action)}`}));
    case 'tree':
      return data.steps.map(step => ({...step, label: text[step.id]}));
    case 'simulation':
      return [...data.scenarios.map(step => ({...step, label: text.scenarios[step.id].title})),
        ...(data.synthdocs?.excerpts ?? []).map(step => ({...step, label: text.excerpts[step.id]}))];
  }
}

function showcaseEvidence(id, navigate) {
  const drawer = showcaseCopy.drawer;
  const cases = showcase.cases.filter(data => data.techniques.includes(id));
  const evidence = element('div', undefined, 'showcase-drawer');
  if (!cases.some(data => data.kind === 'recorded')) {
    const message = cases.some(data => data.kind === 'offline') ? drawer.offline
      : id === 'protocol' && cases.length ? drawer.unused : drawer.missing;
    evidence.append(element('p', message, 'note'));
  }
  for (const data of cases) {
    const row = element('div', undefined, 'showcase-drawer-case');
    const label = showcaseCopy.cases[data.id].title;
    row.append(button(label, () => navigate(data.id), 'link-button'), showcaseBadge(data.kind));
    const targets = showcaseTargets(data).filter(step => step.techniques.includes(id));
    if (targets.length) {
      const details = element('details');
      details.append(element('summary', showcaseFormat(drawer.steps, {count: targets.length})),
        showcaseList(targets.map(step => button(step.label, () => navigate(data.id, step), 'link-button')), 'showcase-list'));
      row.append(details);
    }
    evidence.append(row);
  }
  return evidence;
}

function mountShowcase() {
  const picker = byId('showcase-picker');
  const body = byId('showcase-case');
  const cases = new Map(showcase.cases.map(data => [data.id, data]));
  const renderCase = {audit: showcaseAudit, chain: showcaseChain, edit: showcaseEdit, tree: showcaseTree,
                      simulation: showcaseSimulation};
  let pause;
  function pick(id, target, focus = false) {
    pause?.();
    const data = cases.get(id);
    if (!data) return;
    for (const tab of picker.children) tab.setAttribute('aria-pressed', String(tab.dataset.case === id));
    const copy = showcaseCopy.cases[id];
    const heading = showcaseAnchor(element('h4', copy.title), 'case-title');
    const meta = element('div', undefined, 'showcase-meta');
    meta.append(showcaseBadge(data.kind));
    if (data.round) meta.append(element('span', glossary.rounds[data.round].name));
    if (data.type) meta.append(element('span', glossary.task_types[data.type].name));
    if (data.task) meta.append(element('code', data.task));
    body.replaceChildren(heading, meta, element('p', copy.takeaway, 'case-takeaway'));
    pause = renderCase[id](body, data, target);
    refreshTerms();
    if (focus) {
      const node = [...body.querySelectorAll('[data-showcase-anchor]')].find(node => node.dataset.showcaseAnchor === target?.id) ?? heading;
      node.focus({preventScroll: true});
      node.scrollIntoView({block: 'nearest'});
    }
  }
  for (const id of cases.keys()) {
    const tab = button(showcaseCopy.cases[id].title, () => pick(id));
    tab.dataset.case = id;
    tab.setAttribute('aria-controls', body.id);
    picker.append(tab);
  }
  if (cases.size) pick(cases.keys().next().value);
  else body.append(quiet(showcaseCopy.empty));
  document.addEventListener('portal:tab', event => { if (event.detail !== 'techniques') pause?.(); });
  return (id, target) => pick(id, target, true);
}
