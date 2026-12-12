const byId = id => document.getElementById(id);
const snapshot = JSON.parse(byId('data').textContent);
const content = snapshot.display_content;
const glossary = snapshot.glossary;
const number = new Intl.NumberFormat('zh-CN');
const emptyText = '数据未在本机生成';
const statusNames = { done: '已实现', partial: '部分实现', todo: '尚未实现' };
const verificationNames = { verified: '已有实验证据', implemented: '已实现，待实验验证', partial: '部分实现', todo: '尚未实现' };

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function button(text, onClick, className) {
  const node = element('button', text, className);
  node.type = 'button';
  node.addEventListener('click', onClick);
  return node;
}

function quiet(text = emptyText) {
  return element('p', text, 'empty');
}

const groupName = code => glossary.groups[code].name;
const capacity = (code, round) => round[glossary.groups[code].window];
const taskType = mode => mode === 'qa' ? 'U2' : 'U1';
const decimals = (value, digits = 1) => number.format(Number(value.toFixed(digits)));
const tokenSize = value => {
  if (value >= 1000000) return decimals(value / 1000000, 3) + 'M';
  if (value >= 1000) return decimals(value / 1000, 3) + 'K';
  return number.format(value);
};
const windowPhrase = value => `每次最多 ${tokenSize(value)} token`;
const money = value => value == null ? '—' : '$' + value.toFixed(
  value > 0 && value < 0.001 ? Math.min(10, Math.ceil(-Math.log10(value)) + 2) : 4
);

function namedLabel(section, code) {
  const {name, one_line: summary, explain} = glossary[section][code];
  const label = element('span', undefined, 'named-label');
  label.append(element('span', name), document.createTextNode(' '), element('small', code, 'code-tag'));
  if (section === 'groups') {
    const info = element('button', 'ⓘ', 'name-info');
    info.type = 'button';
    info.setAttribute('aria-label', '了解' + name);
    info.dataset.value = summary;
    info.dataset.label = explain;
    label.append(info);
  }
  return label;
}

function mountTooltips() {
  const tip = byId('tooltip');
  const title = tip.querySelector('strong');
  const body = tip.querySelector('span');
  let active, pinned;
  const markFor = node => node instanceof Element ? node.closest('[data-value]') : null;
  const focusMark = node => markFor(node) || (node.matches('a, button') ? node.querySelector('.term-tip') : null);

  function hide() {
    active?.removeAttribute('aria-describedby');
    active = pinned = null;
    tip.hidden = true;
  }

  function position(x, y) {
    const left = Math.max(8, Math.min(x + 12, innerWidth - tip.offsetWidth - 8));
    const below = y + 12 + tip.offsetHeight <= innerHeight - 8;
    tip.style.left = `${left}px`;
    tip.style.top = `${Math.max(8, below ? y + 12 : y - tip.offsetHeight - 12)}px`;
  }

  function show(mark, x, y) {
    if (active !== mark) hide();
    (mark.closest('dialog') || document.body).append(tip);
    active = mark;
    title.textContent = mark.dataset.value;
    body.textContent = mark.dataset.label;
    tip.hidden = false;
    mark.setAttribute('aria-describedby', 'tooltip');
    if (x === undefined) {
      const bounds = mark.getBoundingClientRect();
      x = bounds.left + bounds.width / 2;
      y = bounds.bottom;
    }
    position(x, y);
  }

  document.addEventListener('pointerover', event => {
    const mark = markFor(event.target);
    if (mark && !pinned && mark !== active) show(mark, event.clientX, event.clientY);
  });
  document.addEventListener('pointermove', event => {
    if (active && !pinned && markFor(event.target) === active) position(event.clientX, event.clientY);
  });
  document.addEventListener('pointerout', event => {
    if (!active || pinned || markFor(event.relatedTarget) === active || markFor(event.target) !== active) return;
    if (document.activeElement === active) show(active);
    else hide();
  });
  document.addEventListener('focusin', event => {
    const mark = focusMark(event.target);
    if (mark) show(mark);
  });
  document.addEventListener('focusout', event => { if (active && focusMark(event.target) === active) hide(); });
  document.addEventListener('click', event => {
    const mark = markFor(event.target);
    if (!mark || pinned === mark) {
      hide();
    } else if (mark.matches('.name-info, .term-tip, .call-key-term')) {
      if (mark.closest('label, summary')) event.preventDefault();
      show(mark);
      pinned = mark;
    }
  });
  document.addEventListener('keydown', event => { if (event.key === 'Escape') hide(); });
  document.addEventListener('portal:tab', hide);
  document.addEventListener('portal:terms', hide);
  window.addEventListener('scroll', hide, true);
  window.addEventListener('resize', hide);
}

const termKeys = Object.fromEntries(Object.keys(glossary.terms).map(term => [term, term]));
for (const term of Object.keys(glossary.terms)) {
  for (const alias of term.split(/ \/ |[（）]/).filter(Boolean)) termKeys[alias] ??= term;
}
const termPattern = new RegExp(Object.keys(termKeys).sort((a, b) => b.length - a.length)
  .map(term => term.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|'), 'g');

function markFirstTerms(root) {
  const seen = new Set();
  for (const mark of root.querySelectorAll('.term-tip')) mark.replaceWith(document.createTextNode(mark.textContent));
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
    acceptNode(node) {
      const parent = node.parentElement;
      const detail = parent.closest('details:not([open])');
      return !node.textContent.trim() || parent.closest('svg, pre, code, select, [hidden], [data-value], #glossary-section, .call-table, .named-label, .hero-value, .no-terms')
        || (detail && parent.closest('summary')?.parentElement !== detail)
        ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT;
    },
  });
  const nodes = [];
  while (walker.nextNode()) nodes.push(walker.currentNode);
  for (const node of nodes) {
    const text = node.textContent;
    const fragment = document.createDocumentFragment();
    let offset = 0;
    for (const match of text.matchAll(termPattern)) {
      const [term] = match;
      const key = termKeys[term];
      // "大窗口" inside the group name "单 Agent · 大窗口" is part of a name, not the term.
      if (seen.has(key) || /·\s*$/.test(text.slice(0, match.index))) continue;
      seen.add(key);
      const mark = element('span', term, 'term-tip');
      if (!node.parentElement.closest('button, a')) mark.tabIndex = 0;
      mark.dataset.value = key;
      mark.dataset.label = glossary.terms[key];
      fragment.append(text.slice(offset, match.index), mark);
      offset = match.index + term.length;
    }
    if (offset) {
      fragment.append(text.slice(offset));
      node.replaceWith(fragment);
    }
  }
}

let termFrame;
function refreshTerms() {
  cancelAnimationFrame(termFrame);
  termFrame = requestAnimationFrame(() => {
    document.dispatchEvent(new Event('portal:terms'));
    const panel = document.querySelector('main > [role="tabpanel"]:not([hidden])');
    if (panel) markFirstTerms(panel);
    if (byId('detail-panel').open) markFirstTerms(byId('detail-body'));
  });
}

function repoURL(path) {
  const encoded = path.split('#')[0].split('/').map(encodeURIComponent).join('/');
  const hash = path.includes('#') ? '#' + encodeURIComponent(path.split('#')[1]) : '';
  if (location.protocol === 'file:') return '../../' + encoded + hash;
  return 'https://github.com/phao1/ases/blob/main/' + encoded + hash;
}

function repoLink(path, text) {
  const link = element('a', text);
  link.href = repoURL(path);
  return link;
}

// Keep the static report and its local-service placeholder usable without the live app.
function groupTaskTabs() {
  const launch = byId('tab-launch');
  const comparison = byId('tab-comparison');
  const parent = element('button', '任务与对比');
  parent.type = 'button';
  parent.id = 'tab-tasks';
  parent.setAttribute('role', 'tab');
  parent.setAttribute('aria-controls', 'tasks');
  comparison.before(parent);

  const panel = element('section');
  panel.id = 'tasks';
  panel.setAttribute('role', 'tabpanel');
  panel.setAttribute('aria-labelledby', parent.id);
  const head = element('div', undefined, 'chapter-title task-heading no-terms');
  const subnav = element('div', undefined, 'task-subtabs');
  subnav.setAttribute('role', 'tablist');
  subnav.setAttribute('aria-label', '任务与对比');
  launch.textContent = '发起与跟踪';
  comparison.textContent = '本机快照对比';
  subnav.append(launch, comparison);
  head.append(element('h2', '任务与对比'), subnav);
  byId('comparison').before(panel);
  panel.append(head, byId('launch'), byId('comparison'));
  byId('comparison').querySelector('.chapter-title p').textContent =
    '这里展示本机保存的对比结果。查看公司评测平台的结果和分析，请到「发起与跟踪」中选择历史任务。';
  return [launch, comparison];
}

function mountTabs() {
  const subtabs = document.documentElement.dataset.portalMode === 'live' ? groupTaskTabs() : [];
  const tabs = [...document.querySelectorAll('.portal-tabs [role="tab"]')];
  const target = tab => tab.getAttribute('aria-controls');
  const targets = [...tabs, ...subtabs].map(target);
  let taskView = 'launch';

  function select(group, id) {
    for (const tab of group) {
      const active = target(tab) === id;
      tab.setAttribute('aria-selected', String(active));
      tab.tabIndex = active ? 0 : -1;
      byId(target(tab)).hidden = !active;
    }
  }

  function activate(id, focus = false, setHash = true) {
    const next = targets.includes(id) ? id : targets[0];
    const child = subtabs.some(tab => target(tab) === next);
    if (child) taskView = next;
    select(tabs, child ? 'tasks' : next);
    select(subtabs, child || next === 'tasks' ? taskView : null);
    if (focus) byId('tab-' + next).focus();
    // Existing deep links and listeners (including replay) use the leaf id.
    const view = next === 'tasks' ? taskView : next;
    if (setHash && location.hash !== '#' + view) history.pushState(null, '', '#' + view);
    document.dispatchEvent(new CustomEvent('portal:tab', {detail: view}));
  }

  for (const group of [tabs, subtabs]) group.forEach((tab, index) => {
    tab.addEventListener('click', () => activate(target(tab)));
    tab.addEventListener('keydown', event => {
      const keys = {ArrowLeft: (index + group.length - 1) % group.length,
                    ArrowRight: (index + 1) % group.length, Home: 0, End: group.length - 1};
      if (!Object.hasOwn(keys, event.key)) return;
      event.preventDefault();
      activate(target(group[keys[event.key]]), true);
    });
  });
  document.addEventListener('click', event => {
    const trigger = event.target.closest('[data-open-tab]');
    if (trigger) activate(trigger.dataset.openTab, true);
  });
  const restore = () => activate(location.hash.slice(1) || (subtabs.length ? 'launch' : targets[0]), false, false);
  window.addEventListener('hashchange', restore);
  window.addEventListener('popstate', restore);
  restore();
  return activate;
}

function mountDetails(activate, openShowcase) {
  const dialog = byId('detail-panel');
  const body = byId('detail-body');
  const modules = new Map(content.modules.map(item => [item.id, item]));
  const techniques = new Map(content.techniques.map(item => [item.id, item]));
  const layer = new Map(content.layers.map(item => [item.id, item.title]));
  const lookupMetric = ref => ref.split('/').reduce((data, key) => (
    Array.isArray(data) ? data.find(item => [item.id, item.label, item.group, item.second].includes(key))
      : data?.[key]
  ), snapshot);
  let opener, afterClose;

  function open(item, description) {
    if (!dialog.open) opener = document.activeElement;
    byId('detail-title').textContent = item.title;
    byId('detail-context').textContent = description;
    body.replaceChildren();
    body.scrollTop = 0;
    if (!dialog.open) dialog.showModal();
  }

  function block(name, ...nodes) {
    body.append(element('section', undefined, 'detail-block'));
    body.lastChild.append(element('h3', name), ...nodes);
  }

  function list(nodes, ordered = false) {
    const result = element(ordered ? 'ol' : 'ul');
    for (const node of nodes) {
      const li = element('li');
      li.append(node);
      result.append(li);
    }
    return result;
  }

  function evidence(item) {
    block('证据与依据', list(item.evidence.map(({ref, text}) => {
      if (!ref.startsWith('snapshot:')) return repoLink(ref, text);
      const value = lookupMetric(ref.slice('snapshot:'.length));
      const label = text + (typeof value === 'number' ? ' · ' + number.format(value) : ' · ' + (value ?? emptyText));
      return button(label, () => { dialog.close(); activate('dashboard', true); }, 'link-button');
    })));
  }

  function code(item) {
    block('代码位置', list(item.code.map(path => repoLink(path, path))));
  }

  function related(label, ids, records, select, tab) {
    const row = element('div', undefined, 'related');
    for (const id of ids) {
      row.append(button(records.get(id).title, () => {
        activate(tab);
        select(records.get(id));
      }));
    }
    block(label, row);
  }

  function moduleDetail(item) {
    open(item, layer.get(item.layer) + ' · ' + statusNames[item.status]);
    block('做什么', ...item.what.map(text => element('p', text)));
    if (item.algorithm.length) block('流程', list(item.algorithm, true));
    block('为什么需要', ...item.why.map(text => element('p', text)));
    code(item);
    evidence(item);
    related('相关技术', item.techniques, techniques, techniqueDetail, 'techniques');
  }

  function techniqueDetail(item) {
    open(item, verificationNames[item.verification] + ' · ' + item.scope);
    const diagram = document.querySelector(`.tech-card[data-technique="${item.id}"] svg`).cloneNode(true);
    body.append(diagram, element('p', item.diagram.caption, 'note'));
    block('问题', element('p', item.problem));
    block('做法', list(item.algorithm, true));
    block('为什么这么做', element('p', item.why));
    evidence(item);
    code(item);
    block('局限', element('p', item.limitation));
    if (item.done?.length || item.gaps?.length) {
      block('现在做到哪一步', element('p', '已完成：'), list(item.done ?? []),
            element('p', '还缺：'), list(item.gaps ?? []));
    }
    if (item.borrowed?.length) block('借鉴了什么', list(item.borrowed));
    if (item.related?.length) {
      block('和相关工作的区别', ...item.related.map(rel => {
        const row = element('p');
        row.append(element('strong', rel.work + '：'), rel.difference);
        return row;
      }));
    }
    if (item.expected?.length) block('期待达到的效果', list(item.expected));
    if (item.questions?.length) {
      const names = new Map((content.questions ?? []).map(q => [q.id, q.text]));
      block('回答哪些研究问题', list(item.questions.map(id => `${id}. ${names.get(id) ?? ''}`)));
    }
    block(showcaseCopy.drawer.title, showcaseEvidence(item.id, (id, step) => {
      afterClose = () => {
        activate('techniques');
        openShowcase(id, step);
      };
      dialog.close();
    }));
    related('相关模块', item.modules, modules, moduleDetail, 'architecture');
  }

  document.addEventListener('click', event => {
    const card = event.target.closest('[data-module], [data-technique]');
    if (!card) return;
    if (card.dataset.module) moduleDetail(modules.get(card.dataset.module));
    else techniqueDetail(techniques.get(card.dataset.technique));
    refreshTerms();
  });
  dialog.addEventListener('close', () => {
    if (afterClose) {
      const navigate = afterClose;
      afterClose = undefined;
      navigate();
    } else if (opener?.getClientRects().length) opener.focus();
    else document.querySelector('[role="tab"][aria-selected="true"]')?.focus();
  });
}

function mountPortal() {
  for (const link of document.querySelectorAll('[data-repo-file]')) {
    link.href = repoURL(link.dataset.repoFile);
  }
  mountTooltips();
  document.addEventListener('portal:tab', refreshTerms);
  document.addEventListener('toggle', event => { if (event.target.matches('details')) refreshTerms(); }, true);
  const activate = mountTabs();
  byId('glossary-open').addEventListener('click', () => {
    activate('design');
    const section = byId('glossary-section');
    section.focus({preventScroll: true});
    section.scrollIntoView({block: 'start'});
  });
  mountDetails(activate, mountShowcase());
  mountArchitecture(content);
  mountCallLegends();
  mountComparison(snapshot.task_comparisons, snapshot.launched_jobs, snapshot.comparison_export);
  if (document.documentElement.dataset.portalMode === 'live') mountLaunch();
}

