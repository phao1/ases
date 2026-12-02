function mountArchitecture(content) {
  const shell = byId('architecture-shell');
  const map = byId('module-map');
  const search = byId('module-search');
  const cards = new Map([...map.querySelectorAll('[data-module]')].map(card => [card.dataset.module, card]));
  const directory = [...byId('module-directory').querySelectorAll('[data-module]')];
  const mode = byId('flow-mode');
  const play = byId('play-task');
  const captions = byId('flow-steps');
  const caption = byId('flow-caption');
  const edgeMap = byId('module-edges');
  const edgeKey = (from, to) => `${from}:${to}`;
  const edges = new Map([...edgeMap.querySelectorAll('.module-edge')].map(edge => [
    edgeKey(edge.dataset.from, edge.dataset.to), edge,
  ]));
  const wire = byId('flow-wire');
  const path = byId('wire-path');
  const dot = byId('wire-dot');
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  const wide = matchMedia('(min-width: 760px)');
  let frame, timer, active, playing = false;

  function stop(message = '播放 ' + groupName('C') + ' 解题的示例步骤。') {
    window.cancelAnimationFrame(frame);
    window.clearTimeout(timer);
    active?.classList.remove('flow-active');
    captions.querySelector('[aria-current]')?.removeAttribute('aria-current');
    active = null;
    playing = false;
    wire.setAttribute('hidden', '');
    caption.textContent = message;
    play.textContent = '播放一个任务';
  }

  function drawEdges() {
    if (!wide.matches || edgeMap.hasAttribute('hidden')) return;
    const bounds = map.getBoundingClientRect();
    if (!bounds.width || !bounds.height) return;
    edgeMap.setAttribute('viewBox', `0 0 ${bounds.width} ${bounds.height}`);
    for (const edge of edges.values()) {
      const source = cards.get(edge.dataset.from);
      const target = cards.get(edge.dataset.to);
      const from = source.getBoundingClientRect();
      const to = target.getBoundingClientRect();
      const x1 = (from.left + from.right) / 2 - bounds.left;
      const x2 = (to.left + to.right) / 2 - bounds.left;
      const y2 = to.top - bounds.top - 3;
      if (from.top !== to.top) {
        const y1 = from.bottom - bounds.top + 2;
        const rail = (y1 + y2) / 2;
        edge.setAttribute('d', `M${x1} ${y1} V${rail} H${x2} V${y2}`);
      } else if (source.nextElementSibling === target) {
        const y = (from.top + from.bottom) / 2 - bounds.top;
        edge.setAttribute('d', `M${from.right - bounds.left + 2} ${y} H${to.left - bounds.left - 3}`);
      } else {
        const rail = from.top - bounds.top - 12;
        edge.setAttribute('d', `M${x1} ${from.top - bounds.top - 2} V${rail} H${x2} V${y2}`);
      }
    }
  }

  function filter() {
    const query = search.value.trim().toLocaleLowerCase();
    const matching = new Set(content.modules.filter(mod => [
      mod.title, mod.subtitle, mod.id, ...mod.what, ...mod.code, ...mod.techniques,
    ].join(' ').toLocaleLowerCase().includes(query)).map(mod => mod.id));
    for (const [id, card] of cards) card.hidden = !matching.has(id);
    for (const entry of directory) entry.closest('li').hidden = !matching.has(entry.dataset.module);
    for (const section of shell.querySelectorAll('.layer-band, .directory-list section')) {
      section.hidden = !section.querySelector('[data-module]:not([hidden], li[hidden] button)');
    }
    for (const arrow of map.querySelectorAll('.band-arrow')) arrow.hidden = Boolean(query);
    map.classList.toggle('filtering', Boolean(query));
    edgeMap.toggleAttribute('hidden', Boolean(query));
    drawEdges();
    byId('module-empty').hidden = matching.size !== 0;
    byId('module-count').textContent = query ? `匹配 ${matching.size} / ${cards.size} 个模块` : `${cards.size} 个模块`;
  }

  function setMode() {
    const qa = mode.value === 'qa';
    byId('b0-unavailable').hidden = qa;
    captions.replaceChildren(...content.flows[mode.value].map(step => element('li', step.caption)));
  }

  function move(previous, current) {
    if (!wide.matches) return;
    const bounds = map.getBoundingClientRect();
    const from = previous?.getBoundingClientRect();
    const to = current.getBoundingClientRect();
    const x = to.right - bounds.left - 8;
    const y = to.top - bounds.top + 8;
    wire.setAttribute('viewBox', `0 0 ${bounds.width} ${bounds.height}`);
    wire.removeAttribute('hidden');
    dot.setAttribute('cx', x);
    dot.setAttribute('cy', y);
    if (!from) {
      path.removeAttribute('d');
      return;
    }
    const edge = edges.get(edgeKey(previous.dataset.module, current.dataset.module));
    if (edge) {
      path.setAttribute('d', edge.getAttribute('d'));
    } else {
      const startX = from.right - bounds.left - 8;
      const startY = from.top - bounds.top + 8;
      const bend = (startY + y) / 2;
      path.setAttribute('d', `M${startX} ${startY} C${startX} ${bend}, ${x} ${bend}, ${x} ${y}`);
    }
    const length = path.getTotalLength();
    function mark(distance) {
      const point = path.getPointAtLength(distance);
      dot.setAttribute('cx', point.x);
      dot.setAttribute('cy', point.y);
    }
    mark(reduced.matches ? length : 0);
    if (reduced.matches) return;
    const started = performance.now();
    function tick(now) {
      const fraction = Math.min(1, (now - started) / 660);
      mark(length * fraction);
      if (fraction < 1 && playing) frame = window.requestAnimationFrame(tick);
    }
    frame = window.requestAnimationFrame(tick);
  }

  function playPath() {
    if (playing) {
      stop('已停止播放。');
      return;
    }
    search.value = '';
    filter();
    stop();
    playing = true;
    play.textContent = '停止播放';
    const route = content.flows[mode.value];

    function step(index) {
      const previous = active;
      previous?.classList.remove('flow-active');
      captions.querySelector('[aria-current]')?.removeAttribute('aria-current');
      active = cards.get(route[index].module);
      active.classList.add('flow-active');
      captions.children[index].setAttribute('aria-current', 'step');
      caption.textContent = `${index + 1} / ${route.length} · ${route[index].caption}`;
      refreshTerms();
      const bounds = active.getBoundingClientRect();
      if (bounds.top < 8 || bounds.bottom > window.innerHeight - 8) {
        active.scrollIntoView({block: 'nearest', behavior: reduced.matches ? 'instant' : 'smooth'});
      }
      move(previous, active);
      timer = window.setTimeout(() => {
        if (index + 1 < route.length) step(index + 1);
        else stop('示例任务已完成。');
      }, reduced.matches ? 900 : 1150);
    }
    step(0);
  }

  search.addEventListener('input', () => { stop(); filter(); });
  byId('progress-toggle').addEventListener('change', event => shell.classList.toggle('show-status', event.target.checked));
  byId('baseline-toggle').addEventListener('change', event => {
    stop();
    byId('baseline-lane').hidden = !event.target.checked;
    byId('map-layout').classList.toggle('with-baseline', event.target.checked);
    refreshTerms();
  });
  mode.addEventListener('change', () => { stop(); setMode(); });
  play.addEventListener('click', playPath);
  document.addEventListener('portal:tab', event => { if (event.detail !== 'architecture') stop(); });
  new ResizeObserver(drawEdges).observe(map);
  window.addEventListener('resize', () => { if (playing) stop(); drawEdges(); });
  setMode();
}
