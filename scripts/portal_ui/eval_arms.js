// The abilities of ASES and the table that chooses which of them each compared plan switches on.
const abilityName = id => glossary.abilities[id]?.name ?? id;
const abilityIds = ['map', 'knowledge', 'experts', 'overview', 'board', 'verify', 'consult', 'recursive'];

const abilityRules = {
  needs: {},
  learn(rows) {
    this.needs = Object.fromEntries(rows.map(row => [row.id, row.needs ?? []]));
  },
  without(on, id) {
    const left = new Set([...on].filter(item => item !== id));
    for (const item of left) if ((this.needs[item] ?? []).some(need => !left.has(need))) return this.without(left, item);
    return left;
  },
  with(on, id) {
    let more = new Set([...on, id]);
    for (const need of this.needs[id] ?? []) more = this.with(more, need);
    return more;
  },
};

// Name a plan by how it differs from everything on or everything off.
function planName({abilities, version}) {
  if (!abilities) return {name: version, note: '平台上已有的程序'};
  const on = new Set(abilities), same = other => other.size === on.size && [...other].every(id => on.has(id));
  const all = new Set(abilityIds);
  const list = ids => ids.map(abilityName).join('、');
  if (same(all)) return {name: '全部打开', note: ''};
  if (!on.size) return {name: '全部关闭', note: '只剩读写文件、搜索和运行命令'};
  for (const id of abilityIds) {
    const without = abilityRules.without(all, id);
    if (same(without)) {
      const also = abilityIds.filter(item => item !== id && !without.has(item));
      return {name: `关掉「${abilityName(id)}」`, off: id, note: also.length ? `依赖它的也关了：${list(also)}` : ''};
    }
  }
  for (const id of abilityIds) {
    const only = abilityRules.with(new Set(), id);
    if (same(only)) {
      const also = abilityIds.filter(item => item !== id && only.has(item));
      return {name: `只开「${abilityName(id)}」`, only: id, note: also.length ? `它依赖的也开了：${list(also)}` : ''};
    }
  }
  return {name: `自选 ${on.size} 项`, note: `打开：${list(abilityIds.filter(id => on.has(id)))}`};
}

function mountEvalArms(panel, changed) {
  const holder = byId('eval-arms-table');
  const add = byId('eval-arm-add');
  const picker = byId('eval-arm-version');
  const limit = 12;
  const all = () => new Set(abilityIds);
  const keyOf = arm => arm.abilities ? abilityIds.filter(id => arm.abilities.has(id)).join() : `@${arm.version}`;
  const presets = {
    ends: () => [all(), new Set()],
    off: () => [all(), ...abilityIds.map(id => abilityRules.without(all(), id))],
    on: () => [new Set(), ...abilityIds.map(id => abilityRules.with(new Set(), id))],
  };
  let arms = [], versions = [], known = false;

  function use(name) {
    const seen = new Set();
    arms = presets[name]().map(abilities => ({abilities})).filter(arm => !seen.has(keyOf(arm)) && seen.add(keyOf(arm)));
    draw();
  }

  function draw() {
    const table = element('table', undefined, 'arms');
    const head = element('tr');
    head.append(element('th', '方案'));
    for (const id of abilityIds) {
      const cell = element('th');
      const label = element('span', abilityName(id), 'arm-ability');
      label.dataset.value = abilityName(id);
      label.dataset.label = glossary.abilities[id].explain;
      label.tabIndex = 0;
      cell.append(label);
      head.append(cell);
    }
    head.append(element('th'));
    const thead = element('thead');
    thead.append(head);
    const body = element('tbody');
    arms.forEach((arm, index) => {
      const row = element('tr');
      const {name, note} = planName({...arm, abilities: arm.abilities && [...arm.abilities]});
      const title = element('th');
      title.scope = 'row';
      title.append(element('span', name));
      if (!index) title.append(element('span', '对照', 'tag'));
      if (note) title.append(element('small', note));
      row.append(title);
      if (arm.abilities) for (const id of abilityIds) {
        const cell = element('td');
        const box = element('input');
        box.type = 'checkbox';
        box.checked = arm.abilities.has(id);
        box.setAttribute('aria-label', `${name}：${abilityName(id)}`);
        box.dataset.arm = index;
        box.dataset.ability = id;
        box.addEventListener('change', () => {
          arm.abilities = box.checked ? abilityRules.with(arm.abilities, id) : abilityRules.without(arm.abilities, id);
          draw();
          holder.querySelector(`[data-arm="${index}"][data-ability="${id}"]`)?.focus();
        });
        cell.append(box);
        row.append(cell);
      } else {
        const cell = element('td', '不受这些开关影响', 'arm-fixed');
        cell.colSpan = abilityIds.length;
        row.append(cell);
      }
      const last = element('td');
      if (index) {
        const remove = button('×', () => { arms.splice(index, 1); draw(); }, 'arm-remove');
        remove.setAttribute('aria-label', `去掉方案：${name}`);
        last.append(remove);
      }
      row.append(last);
      body.append(row);
    });
    table.append(thead, body);
    holder.replaceChildren(table);
    add.disabled = arms.length >= limit;
    const left = versions.filter(row => !arms.some(arm => arm.version === row.label));
    selectOptions(picker, [['', '选择…'], ...left.map(row => [row.label, row.alias ? `${row.label} · ${row.alias}` : row.label])], '');
    byId('eval-arm-program').hidden = !left.length;
    picker.disabled = arms.length >= limit;
    changed();
  }

  for (const preset of panel.querySelectorAll('[data-preset]')) preset.addEventListener('click', () => use(preset.dataset.preset));
  add.addEventListener('click', () => {
    arms.push({abilities: all()});
    draw();
    holder.querySelector(`[data-arm="${arms.length - 1}"]`)?.focus();
  });
  picker.addEventListener('change', () => {
    const row = versions.find(item => item.label === picker.value);
    if (!row) return;
    const engine = (typeof row.engine === 'string' ? row.engine : 'opencode').toLowerCase();
    arms.push({version: row.label, agent_engine: engine === 'cc' ? 'claude-code' : engine});
    draw();
  });

  return {
    catalog({abilities, versions: rows}) {
      known = Boolean(abilities?.length);
      byId('eval-goal').hidden = !known;
      if (!known) return;
      abilityRules.learn(abilities);
      versions = rows.filter(row => !row.binary_missing && !/^ases-[0-9a-f]{12}$/.test(row.label));
      if (arms.length) draw();
      else use('ends');
    },
    value: () => arms.map(arm => arm.abilities ? {abilities: abilityIds.filter(id => arm.abilities.has(id))}
      : {version: arm.version, agent_engine: arm.agent_engine}),
    problem() {
      if (arms.length < 2) return '至少要两种方案才能比较。';
      const keys = arms.map(keyOf);
      const twin = keys.findIndex((key, index) => keys.indexOf(key) !== index);
      return twin < 0 ? '' : `第 ${twin + 1} 种方案和第 ${keys.indexOf(keys[twin]) + 1} 种一样，请改一改。`;
    },
    ready() { return known && !this.problem(); },
  };
}
