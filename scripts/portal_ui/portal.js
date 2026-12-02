const byId = id => document.getElementById(id);
const snapshot = JSON.parse(byId('data').textContent);
const content = snapshot.content;
const number = new Intl.NumberFormat('zh-CN');
const emptyText = '数据未在本机生成';
const statusNames = { done: '已实现', partial: '部分实现', todo: '尚未实现' };
const verificationNames = { verified: '已验证', implemented: '已实现未验证' };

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

function mountTabs() {
  const tabs = [...document.querySelectorAll('[role="tab"]')];
  const targets = tabs.map(tab => tab.getAttribute('aria-controls'));

  function activate(id, focus = false, setHash = true) {
    const next = targets.includes(id) ? id : targets[0];
    tabs.forEach((tab, index) => {
      const active = targets[index] === next;
      tab.setAttribute('aria-selected', String(active));
      tab.tabIndex = active ? 0 : -1;
      byId(targets[index]).hidden = !active;
      if (active && focus) tab.focus();
    });
    if (setHash && location.hash !== '#' + next) history.pushState(null, '', '#' + next);
    document.dispatchEvent(new CustomEvent('portal:tab', {detail: next}));
  }

  tabs.forEach((tab, index) => {
    tab.addEventListener('click', () => activate(targets[index]));
    tab.addEventListener('keydown', event => {
      const keys = {ArrowLeft: (index + tabs.length - 1) % tabs.length,
                    ArrowRight: (index + 1) % tabs.length, Home: 0, End: tabs.length - 1};
      if (!Object.hasOwn(keys, event.key)) return;
      event.preventDefault();
      activate(targets[keys[event.key]], true);
    });
  });
  document.addEventListener('click', event => {
    const trigger = event.target.closest('[data-open-tab]');
    if (trigger) activate(trigger.dataset.openTab, true);
  });
  const restore = () => activate(location.hash.slice(1), false, false);
  window.addEventListener('hashchange', restore);
  window.addEventListener('popstate', restore);
  restore();
  return activate;
}

function mountDetails(activate) {
  const dialog = byId('detail-panel');
  const body = byId('detail-body');
  const modules = new Map(content.modules.map(item => [item.id, item]));
  const techniques = new Map(content.techniques.map(item => [item.id, item]));
  const layer = new Map(content.layers.map(item => [item.id, item.title]));
  const lookupMetric = ref => ref.split('/').reduce((data, key) => (
    Array.isArray(data) ? data.find(item => [item.id, item.label, item.group, item.second].includes(key))
      : data?.[key]
  ), snapshot);
  let opener;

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
    block('为什么有效', element('p', item.why));
    evidence(item);
    code(item);
    block('局限', element('p', item.limitation));
    related('相关模块', item.modules, modules, moduleDetail, 'architecture');
  }

  document.addEventListener('click', event => {
    const card = event.target.closest('[data-module], [data-technique]');
    if (!card) return;
    if (card.dataset.module) moduleDetail(modules.get(card.dataset.module));
    else techniqueDetail(techniques.get(card.dataset.technique));
  });
  dialog.addEventListener('close', () => {
    if (opener?.getClientRects().length) opener.focus();
    else document.querySelector('[role="tab"][aria-selected="true"]')?.focus();
  });
}

function mountPortal() {
  for (const link of document.querySelectorAll('[data-repo-file]')) {
    link.href = repoURL(link.dataset.repoFile);
  }
  const activate = mountTabs();
  mountDetails(activate);
  mountArchitecture(content);
  mountComparison(snapshot.task_comparisons, snapshot.launched_jobs, snapshot.comparison_export);
  if (document.documentElement.dataset.portalMode === 'live') mountLaunch();
}

