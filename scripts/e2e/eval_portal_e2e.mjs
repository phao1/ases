import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {randomUUID} from 'node:crypto';
import {once} from 'node:events';
import {mkdir, mkdtemp, readFile, rm, writeFile} from 'node:fs/promises';
import {createServer} from 'node:net';
import {homedir, tmpdir} from 'node:os';
import {join} from 'node:path';
import {setTimeout as delay} from 'node:timers/promises';
import {fileURLToPath} from 'node:url';

const root = fileURLToPath(new URL('../../', import.meta.url));
const output = join(root, 'runs', 'e2e');
const chromePath = process.env.CHROMIUM ?? join(homedir(), '.cache/ms-playwright/chromium-1255/chrome-linux64/chrome');
const python = process.env.PYTHON ?? 'python3';
const token = randomUUID();
const mockHeaders = {Authorization: 'Bearer ' + token};
const children = [];
const checks = [
  ['A', 'Fresh portal shows connection settings'],
  ['B', 'Refused address, rejected credential, successful test and save'],
  ['C', 'ASES is the default, with existing programs and model suggestions available'],
  ['D', 'One task in history and exactly two remote POSTs'],
  ['E', 'Results collected with page closed, events and JSON download'],
  ['F', 'Connection, task and results survive portal restart'],
  ['G', 'ASES starts on a platform with no versions, uploads once, and finishes'],
  ['H', 'A second ASES launch uploads a new program version'],
  ['I', 'Recorded steps, code changes, grading and files of one task'],
  ['J', 'Ability comparison: choose plans, run them, see which abilities matter'],
  ['K', 'A comparison can be stopped'],
  ['L', 'Optional single ASES check, grading, trace, analysis and feedback export'],
  ['M', 'The six-task paired pilot remains available by explicit selection'],
  ['N', 'Missing cli_package stops only the new check and exports delivery evidence without raw logs'],
  ['O', 'A completed fallback can inspect a late log without another run or an ASES score'],
  ['P', 'A matching version hash and empty CLI listing block dispatch with exportable evidence'],
  ['Q', 'Default one-task pair reports grades, tokens, tool calls, durations and overlap'],
  ['R', 'Read-only checks and explicit repair of two blocked snapshots via the execution-side 422 guard'],
  ['S', 'A configured controller verifies both Web files before dispatch and restores old versions without a new upload'],
].map(([step, description]) => ({step, description, result: 'FAIL', detail: 'Blocked by an earlier step'}));

async function until(read, description, timeout = 12000) {
  const end = Date.now() + timeout;
  do {
    const result = await read();
    if (result) return result;
    await delay(100);
  } while (Date.now() < end);
  throw new Error(`Timed out waiting for ${description}`);
}

function launch(file, args, env = process.env) {
  const child = spawn(file, args, {cwd: root, env, stdio: ['ignore', 'pipe', 'pipe']});
  const service = {child, stdout: '', stderr: '', ended: false};
  for (const channel of ['stdout', 'stderr']) {
    child[channel].setEncoding('utf8');
    child[channel].on('data', chunk => {
      service[channel] = (service[channel] + chunk).slice(-8192);
    });
  }
  service.exit = new Promise(resolve => {
    child.once('close', () => { service.ended = true; resolve(); });
    child.once('error', error => { service.stderr = error.message; service.ended = true; resolve(); });
  });
  children.push(service);
  return service;
}

function checkAlive(service, name) {
  if (service.ended) {
    const reason = service.stderr.replaceAll(token, '[redacted]').trim();
    throw new Error(`${name} exited before it was ready${reason ? ' (' + reason + ')' : ''}`);
  }
}

async function stop(service) {
  if (service.ended) return;
  service.child.kill('SIGTERM');
  await Promise.race([service.exit, delay(2000, null, {ref: false})]);
  if (!service.ended) service.child.kill('SIGKILL');
  await service.exit;
}

async function freePort() {
  const reservation = createServer();
  reservation.listen(0, '127.0.0.1');
  await once(reservation, 'listening');
  const {port} = reservation.address();
  reservation.close();
  await once(reservation, 'close');
  return port;
}

class DevTools {
  constructor(url) {
    this.socket = new WebSocket(url);
    this.sequence = 0;
    this.pending = new Map();
    this.ready = new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        reject(new Error('Timed out connecting to Chromium DevTools'));
        this.socket.close();
      }, 12000);
      this.socket.addEventListener('open', () => { clearTimeout(timer); resolve(); }, {once: true});
      this.socket.addEventListener('error', () => {
        clearTimeout(timer);
        reject(new Error('Could not connect to Chromium DevTools'));
      }, {once: true});
    });
    this.socket.addEventListener('message', event => {
      const message = JSON.parse(event.data);
      const call = this.pending.get(message.id);
      if (!call) return;
      this.pending.delete(message.id);
      clearTimeout(call.timer);
      if (message.error) call.reject(new Error(`${call.method}: ${message.error.message}`));
      else call.resolve(message.result);
    });
    this.socket.addEventListener('close', () => {
      for (const call of this.pending.values()) {
        clearTimeout(call.timer);
        call.reject(new Error('Chromium DevTools disconnected'));
      }
      this.pending.clear();
    });
  }

  async send(method, params = {}, sessionId) {
    await this.ready;
    if (this.socket.readyState !== WebSocket.OPEN) throw new Error('Chromium DevTools is unavailable');
    const id = ++this.sequence;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`Chromium did not respond to ${method}`));
      }, 12000);
      this.pending.set(id, {method, resolve, reject, timer});
      this.socket.send(JSON.stringify({id, method, params, sessionId}));
    });
  }

  async page(url) {
    const {targetId} = await this.send('Target.createTarget', {url: 'about:blank'});
    const {sessionId} = await this.send('Target.attachToTarget', {targetId, flatten: true});
    const page = new Page(this, targetId, sessionId);
    await page.send('Page.enable');
    await page.send('Emulation.setDeviceMetricsOverride', {width: 1440, height: 1050, deviceScaleFactor: 1, mobile: false});
    await page.send('Emulation.setEmulatedMedia', {features: [{name: 'prefers-color-scheme', value: 'light'},
      {name: 'prefers-reduced-motion', value: 'reduce'}]});
    const result = await page.send('Page.navigate', {url});
    assert(!result.errorText, result.errorText);
    await page.wait(() => document.readyState === 'complete' && document.documentElement.dataset.portalMode === 'live',
      'the live portal to finish loading');
    return page;
  }
}

class Page {
  constructor(devtools, targetId, sessionId) {
    this.devtools = devtools;
    this.targetId = targetId;
    this.sessionId = sessionId;
  }

  send(method, params) {
    return this.devtools.send(method, params, this.sessionId);
  }

  async evaluate(fn, ...args) {
    const {result, exceptionDetails} = await this.send('Runtime.evaluate', {
      expression: `(${fn})(...${JSON.stringify(args)})`, awaitPromise: true, returnByValue: true,
    });
    if (exceptionDetails) throw new Error(exceptionDetails.exception?.description ?? 'Browser JavaScript failed');
    return result.value;
  }

  wait(fn, description, ...args) {
    return until(() => this.evaluate(fn, ...args), description);
  }

  visible(selector) {
    return this.wait(query => {
      const node = document.querySelector(query);
      return Boolean(node?.getClientRects().length);
    }, selector, selector);
  }

  async click(selector) {
    await this.visible(selector);
    await this.evaluate(query => {
      const node = document.querySelector(query);
      if (node.disabled) throw new Error('Button or control is disabled: ' + query);
      node.click();
    }, selector);
  }

  async fill(selector, value) {
    await this.visible(selector);
    await this.evaluate((query, text) => {
      const field = document.querySelector(query);
      if (field.disabled || field.readOnly) throw new Error('Field is not editable: ' + query);
      field.value = text;
      field.dispatchEvent(new Event('input', {bubbles: true}));
      field.dispatchEvent(new Event('change', {bubbles: true}));
    }, selector, value);
  }

  async screenshot(filename, selector) {
    await until(() => this.evaluate(() => document.getElementById('launch-connection')?.hidden !== false),
      'the local service banner to hide', 8000);
    await this.visible(selector);
    await this.evaluate(async query => {
      await document.fonts.ready;
      document.querySelector(query).scrollIntoView({block: 'center'});
    }, selector);
    const layout = await this.evaluate(query => {
      const section = document.querySelector(query);
      const bounds = section.getBoundingClientRect();
      return {width: document.documentElement.scrollWidth, viewport: innerWidth,
        inside: bounds.left >= 0 && bounds.right <= innerWidth + 1 && bounds.top >= -1 && bounds.bottom <= innerHeight + 1};
    }, selector);
    assert(layout.width <= layout.viewport && layout.inside, `Layout overflow in ${filename}`);
    const {data} = await this.send('Page.captureScreenshot', {format: 'png'});
    await writeFile(join(output, filename), Buffer.from(data, 'base64'));
  }

  async shot(filename) {
    const {data} = await this.send('Page.captureScreenshot', {format: 'png'});
    await writeFile(join(output, filename), Buffer.from(data, 'base64'));
  }

  close() {
    return this.devtools.send('Target.closeTarget', {targetId: this.targetId});
  }
}

const env = Object.fromEntries(Object.entries(process.env).filter(([name]) => !name.startsWith('ASES_EVAL_')));
const localEnv = {...env, PYTHONPATH: join(root, 'src'), PYTHONUTF8: '1', no_proxy: '127.0.0.1,localhost'};
const settingsSelector = name => `#eval-connection-form [name="${name}"]`;
const formSelector = name => `#eval-platform-form [name="${name}"]`;
const platformSource = '[name="suite-source"][value="eval-platform"]';
const asesChoice = `${formSelector('program')}[value="ases"]`;
const existingChoice = `${formSelector('program')}[value="platform"]`;

async function mockAt(faults = '', requireLogin = true) {
  const service = launch(python, ['-m', 'ases', 'eval', 'mock-server', '--port', '0',
    '--speed', '2', '--auth-token', requireLogin ? token : ''], {...localEnv, ASES_EVAL_MOCK_FAULTS: faults});
  return until(() => {
    checkAlive(service, 'Demo platform');
    return service.stdout.match(/ASES mock eval at (http:\/\/127\.0\.0\.1:\d+\/eval)/)?.[1];
  }, 'the demo platform address');
}

async function cancelWholeSet(page, count) {
  const question = await page.evaluate(() => {
    const confirm = window.confirm;
    let question;
    window.confirm = message => { question = message; return false; };
    try {
      document.querySelector('#eval-start').click();
      return question;
    } finally {
      window.confirm = confirm;
    }
  });
  assert.equal(question, `确定要跑整套吗？共 ${count} 题`);
}

async function portalAt(work, port = 0, automatic = '', controller = '') {
  // A developer may have a live InferHub or an intranet DNS suffix. Neither belongs in this test.
  const offline = [
    'from unittest.mock import patch',
    'from os import environ',
    'from pathlib import Path',
    'from ases.cli import main',
    'def controller(endpoint, packages):',
    '    assert endpoint == environ["MOCK_PLATFORM"] and len(packages) == 2',
    '    assert all(ref > 0 and size > 0 and len(digest) == 64 for ref, size, digest in packages)',
    '    Path(environ["MOCK_CONTROLLER"]).write_text("fixed", encoding="ascii")',
    '    return ["repaired", "verified"]',
    'if environ["MOCK_CONTROLLER"]:',
    '    environ.update(ASES_EVAL_REPAIR_URL=environ["MOCK_PLATFORM"], ASES_EVAL_REPAIR_SSH="fake")',
    '    patch("ases.eval_controller.verify", side_effect=controller).start()',
    'with (patch("ases.eval_diagnosis._inferhub", side_effect=ConnectionRefusedError),',
    '      patch("ases.eval_settings.default_platform", return_value=environ["MOCK_PLATFORM"] or None)):',
    '    raise SystemExit(main())',
  ].join('\n');
  const service = launch(python, ['-c', offline, 'portal', 'serve', '--port', String(port),
    '--jobs-dir', join(work, automatic ? 'fresh' : 'comparisons'), '--models-file', join(work, 'models.json'),
    '--env-file', join(work, 'unused-env-file')], {...localEnv, MOCK_PLATFORM: automatic, MOCK_CONTROLLER: controller});
  const address = await until(() => {
    checkAlive(service, 'ASES portal');
    return service.stdout.match(/ASES portal at (http:\/\/127\.0\.0\.1:\d+)/)?.[1];
  }, 'the ASES portal address');
  return {service, address, port: Number(new URL(address).port)};
}

async function startBrowser(work) {
  const profile = join(work, 'chrome');
  const chrome = launch(chromePath, ['--headless=new', '--no-sandbox', '--disable-dev-shm-usage',
    '--disable-background-networking', '--no-first-run', '--no-default-browser-check', '--no-proxy-server',
    '--remote-debugging-port=0', '--remote-debugging-address=127.0.0.1', `--user-data-dir=${profile}`, 'about:blank']);
  const endpoint = await until(async () => {
    checkAlive(chrome, 'Chromium');
    const discovery = await readFile(join(profile, 'DevToolsActivePort'), 'utf8').catch(error => {
      if (error.code !== 'ENOENT') throw error;
      return '';
    });
    const [port, path] = discovery.trim().split(/\r?\n/);
    return path && `ws://127.0.0.1:${port}${path}`;
  }, 'Chromium DevTools');
  const browser = new DevTools(endpoint);
  await browser.send('Browser.setDownloadBehavior', {behavior: 'allow', downloadPath: join(work, 'downloads')});
  return browser;
}

async function api(address, path, headers) {
  const response = await fetch(address + path, {headers, signal: AbortSignal.timeout(3000)});
  assert(response.ok, `${path} returned HTTP ${response.status}`);
  return response.json();
}

async function check(index, run) {
  const entry = checks[index];
  try {
    entry.detail = await run() ?? '';
    entry.result = 'PASS';
  } catch (error) {
    entry.detail = String(error.message).replaceAll(token, '[redacted]').replace(/\s+/g, ' ');
    throw error;
  }
}

async function selectQuick(page) {
  await page.wait(() => document.querySelector('#experiment-recipe').value === 'smoke' &&
    !document.querySelector('#experiment-start').disabled, 'the paired default');
  await page.click('#experiment-adjust summary');
  await page.fill('#experiment-recipe', 'quick');
  await page.wait(() => document.querySelector('#experiment-total').textContent.includes('共 1 次作答') &&
    !document.querySelector('#experiment-start').disabled, 'the explicit single-arm check');
  await page.click('#experiment-adjust summary');
}

async function main() {
  await mkdir(output, {recursive: true});
  const work = await mkdtemp(join(tmpdir(), 'ases-eval-e2e-'));
  let browser, page, portal, mock, jobId, asesMock, asesJob;
  try {
    await check(0, async () => {
      await mkdir(join(work, 'downloads'));
      await writeFile(join(work, 'models.json'), JSON.stringify({default: 'offline-demo', profiles: {
        'offline-demo': {model: 'local-demo-model', base_url: 'http://127.0.0.1:1/v1', context_window: 32000, free: true},
      }}));
      mock = await mockAt();
      portal = await portalAt(work);
      browser = await startBrowser(work);
      page = await browser.page(portal.address);
      await page.visible('#experiment-builder');
      assert.deepEqual(await page.evaluate(() =>
        [...document.querySelectorAll('.task-modes input')].map(input => input.value)),
        ['experiment', 'eval-platform', 'local', 'compare']);
      await page.click('[name="suite-source"][value="compare"]');
      await page.visible('#launch-form');
      assert(await page.evaluate(() => document.querySelector('#launch-form [value="B0"]').disabled));
      await page.fill('#launch-form select[name="mode"]', 'qa');
      await page.visible('#launch-answer-format');
      await page.click('#glossary-open');
      await page.fill('#glossary-search', 'B0');
      assert(await page.evaluate(() => document.querySelector('#glossary-section dl > div:not([hidden])')
        .textContent.includes('不能再查文件或改代码')));
      await page.click('#glossary-section button');
      await page.click('#tab-reports');
      await page.visible('#comparison');
      await page.click('#tab-dashboard');
      await page.visible('#dashboard');
      await page.click('.report-source [data-history]');
      assert(await page.evaluate(() => document.activeElement.id === 'launch-history-title'
        && !document.querySelector('#launch-form [value="B0"]').disabled
        && document.querySelector('#launch-form select[name="mode"]').value === 'qa'));
      await page.click(platformSource);
      await page.wait(() => document.querySelector('#eval-platform-status').textContent.includes('第一次使用'),
        'the fresh connection message');
      await page.visible('#eval-save-connection');
      await page.screenshot('01-fresh.png', '#launch-platform-eval');
    });

    await check(1, async () => {
      const clickTest = async () => {
        await page.click('#eval-test-connection');
        await page.visible('#eval-connection-steps li:last-child');
        return page.evaluate(() => Array.from(document.querySelectorAll('#eval-connection-steps li'), row =>
          ({ok: row.dataset.ok === 'true', text: row.textContent})));
      };
      await page.fill(settingsSelector('base_url'), `http://127.0.0.1:${await freePort()}/eval`);
      let report = await clickTest();
      assert(!report[0].ok && /拒绝连接.*检查端口/.test(report[0].text));
      await page.fill(settingsSelector('base_url'), mock + '/redoc#section');
      await page.click('#eval-connection-auth summary');
      await page.fill(settingsSelector('auth'), 'bearer');
      await page.fill(settingsSelector('credential'), 'invalid-demo-credential');
      report = await clickTest();
      assert(report[0].ok && !report[1].ok && /HTTP 401.*凭据/.test(report[1].text));
      await page.fill(settingsSelector('credential'), token);
      report = await clickTest();
      assert(report.length === 5 && report.every(row => row.ok));
      await page.screenshot('02-connection-check.png', '#launch-platform-eval');
      await page.click('#eval-save-connection');
      await page.visible(formSelector('eval_set'));
      await page.wait(() => !document.querySelector('#eval-connection').open, 'the saved connection to close');
      const saved = await api(portal.address, '/api/eval/settings');
      assert(saved.configured && saved.source === 'local' && saved.has_credential && !('credential' in saved));
      assert(!JSON.stringify(saved).includes(token));
      await page.screenshot('02-saved.png', '#launch-platform-eval');
    });

    await check(2, async () => {
      assert(await page.evaluate(selector => document.querySelector(selector).checked &&
        document.querySelector('#eval-engine-field').hidden && document.querySelector('#eval-program-field').hidden &&
        document.querySelector('#eval-start').textContent === '开始评测 ASES', asesChoice));
      await page.wait(() => document.querySelector('#eval-platform-form [name="task_choice"]').value === 'expr-try-catch-errors',
        'the first task to be filled in');
      assert(await page.evaluate(() => {
        const form = document.querySelector('#eval-platform-form').elements;
        return form.eval_set.value === 'perf-acceptance' && form.model_choice.value === 'myai/deepseek-v3.2' &&
          !document.querySelector('#eval-start').disabled && !document.querySelector('#eval-more').open;
      }), 'One press should be enough to start');
      await page.screenshot('03-ready.png', '#launch-platform-eval');
      await page.click('#eval-more summary');
      await page.click(existingChoice);
      assert(await page.evaluate(() => document.querySelector('#eval-start').textContent === '开始评测'));
      for (const engine of ['opencode', 'claude-code']) {
        const response = await fetch(mock + '/api/versions', {
          method: 'POST',
          headers: {Authorization: 'Bearer ' + token, 'Content-Type': 'application/json'},
          body: JSON.stringify({label: engine + '-unuploaded', engine}),
          signal: AbortSignal.timeout(3000),
        });
        assert.equal(response.status, 201);
      }
      await page.click('#eval-load-catalog');
      await page.wait(() => [...document.querySelectorAll('#eval-platform-form [name="version"] option')]
        .some(option => option.value === 'opencode-unuploaded'), 'the refreshed version list');

      const choices = () => page.evaluate(() => {
        const form = document.querySelector('#eval-platform-form').elements;
        const options = select => Object.fromEntries([...select.options].map(option => [option.value, option.textContent]));
        return {suites: form.eval_set.length, versions: options(form.version), version: form.version.value,
          models: options(form.model_choice), model: form.model_choice.value};
      });
      const oc = await choices();
      assert.equal(oc.suites, 9);
      assert.equal(oc.version, 'opencode-1.14.1');
      assert.equal(oc.versions[oc.version], oc.version);
      assert.equal(oc.versions['opencode-unuploaded'], 'opencode-unuploaded（未上传程序）');
      assert.equal(oc.model, 'myai/deepseek-v3.2');
      assert.match(oc.models['myai/qwen3-coder'], /qwen3-coder · 用过 \d+ 次 · 最近 \d{4}-\d{2}-\d{2}/);
      assert.equal(oc.models['myai/gateway-demo-model'], 'myai/gateway-demo-model');
      assert.equal(oc.models['local-demo-model'], 'local-demo-model · 本机配置');
      assert.deepEqual(Object.keys(oc.models).slice(-3), ['myai/gateway-demo-model', 'local-demo-model', '']);
      await page.fill(formSelector('agent_engine'), 'claude-code');
      const cc = await choices();
      assert.equal(cc.version, 'claude-code-2.1.3');
      assert.equal(cc.versions[cc.version], cc.version);
      assert.equal(cc.versions['claude-code-unuploaded'], 'claude-code-unuploaded（未上传程序）');
      assert.equal(cc.model, 'claude-sonnet-4-5');
      assert(Object.keys(cc.versions).every(version => version.startsWith('claude-code-')));
      assert.equal(cc.models['gateway-demo-model'], 'gateway-demo-model');
      assert(Object.keys(cc.models).every(model => !model.startsWith('myai/')));
      assert.deepEqual(Object.keys(cc.models).slice(-3), ['gateway-demo-model', 'local-demo-model', '']);
      await page.click(asesChoice);
      assert.equal((await choices()).model, 'myai/deepseek-v3.2');
      await page.click(existingChoice);
      await page.fill(formSelector('model_choice'), '');
      await page.fill(formSelector('model'), 'claude-opus-4-5');
      assert(await page.evaluate(() => document.querySelector('#eval-manual-model input').value === 'claude-opus-4-5'));
      await page.screenshot('03-model-and-program.png', '#launch-platform-eval');
    });

    await check(3, async () => {
      await page.fill(formSelector('eval_set'), 'swe-bench-pro-v2-python');
      await page.wait(() => document.querySelector('#eval-platform-form [name="task_choice"]').value === 'pro-v2-py-01',
        'the task list');
      await page.fill(formSelector('task_choice'), '');
      await cancelWholeSet(page, 237);
      assert.equal((await api(mock, '/_mock/status', mockHeaders)).run_posts, 0);
      await page.fill(formSelector('task_choice'), '*');
      await page.fill(formSelector('tasks'), 'pro-v2-py-01');
      await page.fill(formSelector('repeats'), '2');
      await page.click('#eval-start');
      await page.wait(() => document.querySelectorAll('#launch-jobs .launch-history-item').length === 1,
        'one job in task history');
      const {jobs} = await api(portal.address, '/api/jobs');
      assert.equal(jobs.length, 1);
      jobId = jobs[0].id;
      const headers = {Authorization: 'Bearer ' + token};
      await until(async () => (await api(mock, '/_mock/status', headers)).run_posts >= 2, 'two remote submissions');
      assert.equal((await api(mock, '/_mock/status', headers)).run_posts, 2);
      const posted = (await api(mock, '/api/runs', headers)).filter(row => row.label.includes(jobId));
      assert.deepEqual(posted.map(row => row.repeat_index).sort(), [1, 2]);
      assert(posted.every(row => row.tasks_subset.join() === 'pro-v2-py-01' && row.model === 'claude-opus-4-5'));
    });

    await check(4, async () => {
      await page.close();
      await until(async () => (await api(portal.address, '/api/jobs/' + jobId)).finished_at, 'background results', 45000);
      page = await browser.page(portal.address);
      await page.click('#tab-launch');
      await page.click(platformSource);
      await page.click('#launch-jobs .launch-history-item');
      await page.wait(() => document.querySelectorAll('#eval-job-rounds .eval-results button').length === 2 &&
        document.querySelector('#eval-job-rounds').textContent.includes('判题完成'), 'per-task results and events');
      assert(await page.evaluate(() => document.querySelector('#launch-new').hidden), 'A chosen task should replace the form');
      await page.click('#eval-job-report');
      const download = await until(() => readFile(join(work, 'downloads', 'eval-results.json'), 'utf8')
        .catch(error => { if (error.code !== 'ENOENT') throw error; }), 'the downloaded JSON report');
      const report = JSON.parse(download);
      assert.equal(report.id, jobId);
      assert.deepEqual(report.rounds.map(round => round.attempts[0].resolved), [true, false]);
      assert(report.rounds.every(round => round.events.some(event => event.event_type === 'done')));
      assert.equal((await api(mock, '/_mock/status', {Authorization: 'Bearer ' + token})).run_posts, 2);
      await page.screenshot('04-results-and-events.png', '#eval-job');
    });

    await check(5, async () => {
      await page.close();
      await stop(portal.service);
      portal = await portalAt(work, portal.port);
      page = await browser.page(portal.address);
      await page.visible('#experiment-preview');
      assert(await page.evaluate(() => document.querySelector('#tab-launch').getAttribute('aria-selected') === 'true'));
      await page.click(platformSource);
      await page.visible(formSelector('eval_set'));
      await page.click('#eval-connection summary');
      await page.wait(() => document.querySelector('#eval-connection-source').textContent.includes('本机保存'),
        'the saved connection source');
      assert.equal(await page.evaluate(() => document.querySelector('#eval-connection-form [name="credential"]').value), '');
      await page.click('#launch-jobs .launch-history-item');
      await page.wait(() => document.querySelectorAll('#eval-job-rounds .eval-results button').length === 2, 'results after restart');
      const result = await api(portal.address, '/api/jobs/' + jobId + '/report');
      assert(result.finished_at && result.can_sync && result.rounds.length === 2);
    });

    await check(6, async () => {
      asesMock = await mockAt('no-versions');
      await page.click('#launch-back');
      assert.deepEqual(await api(asesMock, '/api/versions', mockHeaders), []);
      await page.fill(settingsSelector('base_url'), asesMock);
      await page.fill(settingsSelector('credential'), token);
      await page.click('#eval-save-connection');
      await page.wait(() => document.querySelector('#eval-platform-status').textContent.includes('共 9 套') &&
        !document.querySelector('#eval-start').disabled, 'the ASES start button with no platform versions');
      assert(await page.evaluate(selector => document.querySelector(selector).checked, asesChoice));
      await page.fill(formSelector('eval_set'), 'swe-bench-pro-v2-python');
      await page.wait(() => document.querySelector('#eval-platform-form [name="task_choice"]').value === 'pro-v2-py-01',
        'the task list');
      await page.fill(formSelector('task_choice'), '');
      await cancelWholeSet(page, 237);
      assert.equal((await api(asesMock, '/_mock/status', mockHeaders)).run_posts, 0);
      await page.fill(formSelector('task_choice'), 'pro-v2-py-01');
      await page.click('#eval-start');
      const launch = await until(async () => (await api(portal.address, '/api/jobs')).jobs.find(row => row.id !== jobId),
        'the ASES job to appear in history');
      asesJob = await until(async () => {
        const result = await api(portal.address, '/api/jobs/' + launch.id);
        return result.finished_at && result;
      }, 'the ASES job to finish', 45000);
      assert.equal(asesJob.status, 'done');
      assert.equal(asesJob.spec.program, 'ases');
      assert.match(asesJob.spec.version, /^ases-[0-9a-f]{12}$/);
      const versions = await api(asesMock, '/api/versions', mockHeaders);
      assert.equal(versions.length, 1);
      assert.equal(versions[0].label, asesJob.spec.version);
      assert.equal(versions[0].file_sha256, asesJob.spec.sha256);
      const counts = await api(asesMock, '/_mock/status', mockHeaders);
      assert.equal(counts.run_posts, 1);
      assert.equal(counts.upload_posts, 1);
      await page.wait(version => document.querySelector('#eval-job-meta').textContent.includes(`ASES（${version}）`) &&
        document.querySelector('#eval-job-status').textContent === '已完成' &&
        document.querySelector('#eval-job-progress [aria-current="step"]')?.textContent === '完成' &&
        document.querySelector('#eval-job-rounds tbody tr')?.firstElementChild.textContent === 'pro-v2-py-01',
        'the ASES program, finished step and task short ID', asesJob.spec.version);
    });

    await check(7, async () => {
      await page.click('#launch-back');
      await page.click('#eval-start');
      const launch = await until(async () => (await api(portal.address, '/api/jobs')).jobs
        .find(row => row.id !== jobId && row.id !== asesJob.id), 'the next ASES job');
      const result = await until(async () => {
        const job = await api(portal.address, '/api/jobs/' + launch.id);
        return job.finished_at && job;
      }, 'the second ASES job to finish', 45000);
      assert.equal(result.status, 'done');
      assert.notEqual(result.spec.version, asesJob.spec.version);
      assert.notEqual(result.spec.sha256, asesJob.spec.sha256);
      const counts = await api(asesMock, '/_mock/status', mockHeaders);
      assert.equal(counts.run_posts, 2);
      assert.equal(counts.upload_posts, 2);
    });

    await check(8, async () => {
      await page.wait(() => document.querySelector('#eval-job-status').textContent === '已完成', 'the finished job');
      await page.click('#eval-job-rounds .eval-results button');
      const said = text => page.wait(value => document.querySelector('#eval-drawer-body').textContent.includes(value), text, text);
      const tab = name => page.evaluate(value => [...document.querySelectorAll('.eval-drawer-tabs button')]
        .find(button => button.textContent === value).click(), name);
      await said('运行命令');
      await said('用到的能力');
      await page.evaluate(() => document.querySelector('.event-error details').open = true);
      await said('AssertionError');
      await page.shot('05-task-steps.png');
      await page.evaluate(() => document.querySelector('[name="event-filter"][value="ability"]').click());
      assert(await page.evaluate(() => {
        const shown = [...document.querySelectorAll('.events .event:not([hidden])')];
        return shown.length > 0 && shown.every(node => node.dataset.ability);
      }), 'The filter should leave only ability steps');
      await tab('改动');
      await said('error(position=position)');
      await page.shot('06-task-changes.png');
      await tab('判题');
      await said('test_error_position');
      await page.shot('07-task-grading.png');
      await tab('全部文件');
      await said('每次模型请求的原文');
      await page.evaluate(() => [...document.querySelectorAll('.files > li')]
        .find(row => row.textContent.includes('每次模型请求的原文')).querySelector('button').click());
      await said('[REDACTED]');
      assert(!await page.evaluate(() => document.body.textContent.includes('synthetic-log-fixture')));
      await page.shot('08-task-files.png');
      await page.evaluate(() => document.querySelector('#eval-drawer').close());
    });

    const compare = async preset => {
      await page.click('#launch-back');
      await page.click('[name="goal"][value="compare"]');
      await page.fill(formSelector('eval_set'), 'perf-acceptance');
      await page.wait(() => document.querySelector('#eval-platform-form [name="task_choice"]').options.length > 10 &&
        document.querySelector('#eval-platform-form [name="task_choice"]').value === '', 'the whole set as the default');
      await page.click(`[data-preset="${preset}"]`);
    };
    const start = async pattern => {
      const question = await page.evaluate(() => {
        let asked;
        window.confirm = message => { asked = message; return true; };
        document.querySelector('#eval-start').click();
        return new Promise(resolve => setTimeout(() => resolve(asked), 500));
      });
      assert.match(question, pattern);
      const listed = await until(async () => (await api(portal.address, '/api/jobs')).jobs
        .find(row => row.kind === 'ablation' && !row.finished_at), 'the comparison in history', 30000);
      return listed.id;
    };

    await check(9, async () => {
      await compare('off');
      assert.deepEqual(await page.evaluate(() => [...document.querySelectorAll('.arms tbody tr')].map(row =>
        row.querySelector('th span').textContent)), ['全部打开', '关掉「资料目录」', '关掉「收录文档」', '关掉「区域专家」',
        '关掉「先看全貌」', '关掉「共享白板」', '关掉「交卷前核对」', '关掉「互相提问」', '关掉「大块继续拆」']);
      await page.screenshot('09-compare-form.png', '#eval-arms-table');
      await page.click('[data-preset="ends"]');
      await page.click('#eval-arm-add');
      assert(await page.evaluate(() => document.querySelector('#eval-start').disabled), 'Two equal plans cannot start');
      await page.click('[data-arm="2"][data-ability="board"]');
      await page.wait(() => !document.querySelector('#eval-start').disabled, 'three different plans');
      const id = await start(/3 种方案各跑 12 题、1 轮，共 36 次/);
      const result = await until(async () => {
        const job = await api(portal.address, '/api/jobs/' + id);
        return job.finished_at && job.arms.every(arm => arm.uses.traced === arm.stats.runs) && job;
      }, 'the comparison and all its logs', 90000);
      assert.deepEqual(result.arms.map(arm => arm.abilities.length), [8, 0, 4]);
      assert.equal(new Set(result.arms.map(arm => arm.version)).size, 3);
      assert.equal(result.tasks.length, 12);
      assert(result.arms[0].stats.pass_rate > result.arms[1].stats.pass_rate);
      assert.equal(result.arms[1].uses.abilities.experts.runs, 0);
      assert(result.arms[0].uses.abilities.experts.runs > 0);
      await page.wait(() => document.querySelectorAll('.eval-plans tbody tr').length === 3 &&
        document.querySelectorAll('.eval-uses tbody tr').length === 3 &&
        document.querySelector('#eval-job-status').textContent === '已完成', 'the finished comparison on the page');
      await page.shot('10-comparison.png');
      await page.click('.eval-plans tbody tr:nth-child(2) button');
      await page.visible('#eval-job-parent');
      await page.wait(() => document.querySelector('#eval-job-title').textContent.startsWith('全部关闭'), 'one plan of the comparison');
      await page.click('#eval-job-parent');
      await page.wait(() => document.querySelectorAll('.eval-plans tbody tr').length === 3, 'the comparison again');
      assert.equal((await api(portal.address, '/api/jobs')).jobs.filter(row => row.kind === 'ablation').length, 1);
    });

    await check(10, async () => {
      await compare('ends');
      const id = await start(/2 种方案/);
      await page.click('#eval-job-stop');
      const stopped = await until(async () => {
        const job = await api(portal.address, '/api/jobs/' + id);
        return job.finished_at && job;
      }, 'the stopped comparison', 30000);
      assert.equal(stopped.status, 'aborted');
      await page.wait(() => document.querySelector('#eval-job-status').textContent === '已停止', 'the stopped status', 12000);
    });
    await check(11, async () => {
      await page.close();
      await stop(portal.service);
      const pilotMock = await mockAt('no-versions', false);
      asesMock = pilotMock;
      portal = await portalAt(work, 0, pilotMock);
      page = await browser.page(portal.address + '/#launch');
      await selectQuick(page);
      await page.wait(() => document.querySelectorAll('#experiment-preview code').length === 1 &&
        document.querySelector('#experiment-total').textContent.includes('共 1 次作答'), 'the single task');
      assert.deepEqual(await page.evaluate(() => {
        const el = key => document.getElementById('experiment-' + key);
        return [el('recipe').value, el('suite').value, el('model').value, el('inferhub').checked,
          el('adjust').open, el('start').disabled, el('start').getBoundingClientRect().bottom < 720];
      }), ['quick', 'perf-acceptance', 'gateway-demo-model', true, false, false, true]);
      assert.equal((await api(portal.address, '/api/eval/settings')).source, 'automatic');
      assert.deepEqual((await api(portal.address, '/api/jobs')).jobs, []);
      assert.equal((await api(pilotMock, '/_mock/status')).run_posts, 0);
      assert.deepEqual(await api(pilotMock, '/api/versions'), []);
      await page.screenshot('11-quick.png', '#experiment-builder');
      const started = Date.now();
      await page.click('#experiment-start');
      const id = await until(async () => (await api(portal.address, '/api/jobs')).jobs[0]?.id, 'single check', 45000);
      const job = await until(async () => {
        const result = await api(portal.address, '/api/jobs/' + id);
        return result.diagnosis.status === 'ready' && result;
      }, 'the single attempt analysis', 90000);
      assert.equal((await api(pilotMock, '/_mock/status')).run_posts, 1);
      assert.equal((await api(pilotMock, '/api/versions')).length, 1);
      assert.deepEqual(job.experiment.tasks, ['expr-try-catch-errors']);
      assert.equal(job.experiment.attempts, 1);
      assert.equal(job.experiment.arms[0].time_limit_s, 300);
      assert.equal(job.experiment_metrics.comparisons.length, 0);
      assert(job.experiment_metrics.check.graded && job.experiment_metrics.check.trace);
      assert.equal(job.experiment_metrics.check.patch, 'nonempty');
      assert(!job.experiment_metrics.check.verified && job.diagnosis.note.includes('InferHub'));
      await page.visible('#experiment-feedback');
      assert(await page.evaluate(() => document.querySelector('#experiment-check').textContent.includes('模拟联调')));
      await page.shot('12-quick-report.png');
      await page.click('#experiment-feedback');
      const json = await until(() => readFile(join(work, 'downloads', 'ases-feedback-quick.json'), 'utf8')
        .catch(error => { if (error.code !== 'ENOENT') throw error; }), 'single check feedback');
      const feedback = JSON.parse(json);
      assert(feedback.simulated && feedback.check.passed && feedback.diagnosis.total_failures === 0);
      assert.equal(feedback.tasks[0].task, 'T1');
      for (const secret of [id, job.spec.model, job.spec.eval_set, 'evaluation_id', 'attempt_id', ...job.experiment.tasks]) {
        assert(!json.includes(secret), 'Check export must omit internal identifiers');
      }
      return 'Mock platform, click to feedback in ' + ((Date.now() - started) / 1000).toFixed(1) + ' s';
    });
    await check(12, async () => {
      await page.click('#launch-back');
      await page.click('#experiment-adjust summary');
      await page.fill('#experiment-recipe', 'pilot');
      await page.wait(() => document.querySelectorAll('#experiment-preview code').length === 6 &&
        document.querySelector('#experiment-total').textContent.includes('18 次作答'), 'the paired pilot scope');
      await page.screenshot('11-pilot.png', '#experiment-builder');
      await page.click('#experiment-start');
      const id = await until(async () => (await api(portal.address, '/api/jobs')).jobs
        .find(row => row.title.startsWith('首轮试跑'))?.id, 'the frozen experiment', 45000);
      const job = await until(async () => {
        const result = await api(portal.address, '/api/jobs/' + id);
        return result.diagnosis.status === 'ready' && result;
      }, 'recorded traces and rule analysis', 90000);
      assert.deepEqual(job.experiment.arms.map(arm => arm.window), [200000, 1000000, 200000]);
      assert(job.experiment.inferhub && job.experiment.attempts === 18);
      assert.equal((await api(asesMock, '/_mock/status')).run_posts, 4);
      assert.equal(job.experiment_metrics.comparisons.length, 3);
      assert.equal(job.diagnosis.source, 'rules');
      assert(job.diagnosis.note.includes('InferHub'));
      await page.visible('#experiment-feedback');
      assert.equal(await page.evaluate(() => document.querySelectorAll('.experiment-goals tbody tr').length), 6);
      await page.shot('12-pilot-report.png');
      await page.click('#experiment-feedback');
      const json = await until(() => readFile(join(work, 'downloads', 'ases-feedback-pilot.json'), 'utf8')
        .catch(error => { if (error.code !== 'ENOENT') throw error; }), 'feedback JSON');
      const feedback = JSON.parse(json);
      assert.equal(feedback.tasks.length, 6);
      assert(feedback.simulated && feedback.tasks[0].task === 'T1');
      for (const secret of [id, job.spec.model, job.spec.eval_set, 'evaluation_id', 'attempt_id', ...job.experiment.tasks]) {
        assert(!json.includes(secret), 'Feedback must not export platform identifiers');
      }
    });
    await check(13, async () => {
      await page.close();
      await stop(portal.service);
      const fallbackMock = await mockAt('no-versions,missing-cli-package', false);
      portal = await portalAt(work, 0, fallbackMock);
      page = await browser.page(portal.address + '/#launch');
      await selectQuick(page);
      await page.wait(() => document.querySelectorAll('#experiment-preview code').length === 1 &&
        !document.querySelector('#experiment-start').disabled, 'the default check');
      await page.click('#experiment-start');
      const id = await until(async () => (await api(portal.address, '/api/jobs')).jobs
        .find(row => row.runner_fault === 'missing_cli_package' && row.status === 'aborted')?.id,
        'runner fallback detected and stopped', 60000);
      const job = await api(portal.address, '/api/jobs/' + id);
      assert.equal((await api(fallbackMock, '/_mock/status')).run_posts, 1);
      assert.equal(job.arms[0].stats.graded, 0);
      assert(!job.experiment_metrics.check.verified);
      const [round] = job.arms[0].rounds;
      assert(round.abort_attempted && !round.abort_failed && round.delivery.auto_stop);
      await page.wait(() => document.querySelector('#eval-job-status').textContent.includes('平台未能获取程序包 · 已停止'),
        'quarantined run');
      await page.click('.eval-delivery button');
      await page.wait(() => document.querySelector('#eval-drawer-body').textContent.includes('平台还没有返回程序日志'),
        'empty log with banner');
      await page.evaluate(() => document.querySelector('#eval-drawer').close());
      await page.click('.eval-delivery-save');
      const json = await until(() => readFile(join(work, 'downloads', 'ases-delivery-' + round.evaluation_id + '.json'), 'utf8')
        .catch(error => { if (error.code !== 'ENOENT') throw error; }), 'delivery diagnostics');
      const evidence = JSON.parse(json);
      assert.equal(evidence.runner_fault, 'missing_cli_package');
      assert(evidence.recorded.local_binary && evidence.current.run_version_matches);
      assert.equal(evidence.current.run_version_id, evidence.current.version_id);
      assert(evidence.current.hash_matches && evidence.current.size === evidence.recorded.expected_size);
      assert.equal(evidence.current.slot, 'present');
      assert(evidence.recorded.implicit_kind, 'the mock accepted the CLI selector before the runner fell back');
      for (const value of [id, job.spec.model, job.spec.eval_set, 'OPENCODE_BIN', 'http:', ...job.experiment.tasks]) {
        assert(!json.includes(value), 'Only version and delivery metadata belong in delivery diagnostics');
      }
    });
    await check(14, async () => {
      await page.close();
      await stop(portal.service);
      const lateMock = await mockAt('no-versions,finished-fallback,changed-inventory', false);
      portal = await portalAt(work, 0, lateMock);
      page = await browser.page(portal.address + '/#launch');
      await selectQuick(page);
      await page.wait(() => document.querySelectorAll('#experiment-preview code').length === 1 &&
        !document.querySelector('#experiment-start').disabled, 'a fresh check');
      await page.click('#experiment-start');
      const id = await until(async () => (await api(portal.address, '/api/jobs')).jobs
        .find(row => row.runner_fault && row.status === 'done')?.id, 'completed fallback', 60000);
      await page.wait(() => document.querySelector('.eval-execution')?.textContent.includes('平台判题通过') &&
        !document.querySelector('.eval-read-again').disabled, 'a quarantined platform pass');
      await page.click('.eval-read-again');
      await page.wait(() => document.querySelector('.eval-execution')?.textContent.includes('HTTP 404') &&
        !document.querySelector('.eval-read-again').disabled, 'a specific download failure');
      await page.click('.eval-read-again');
      await page.wait(() => document.querySelector('.eval-execution')?.textContent.includes('OpenCode 终端输出') &&
        !document.querySelector('.eval-read-again').disabled, 'console output kept out of ASES metrics');
      await page.click('.eval-read-again');
      await page.wait(() => document.querySelector('.eval-execution')?.textContent.includes('缺少 ASES 执行字段'),
        'the recovered log without ASES telemetry');
      await page.click('.eval-execution-save');
      const json = await until(() => readFile(join(work, 'downloads', 'ases-execution.json'), 'utf8')
        .catch(error => { if (error.code !== 'ENOENT') throw error; }), 'the execution report');
      const result = await api(portal.address, '/api/jobs/' + id);
      const report = JSON.parse(json);
      const row = report.reads[0];
      assert(row.platform_passed && row.code === 'no_ases' && row.envelope === 'log');
      assert(row.format.finish_events === 1 && report.excluded_from_ases);
      assert(report.delivery.recorded.receipt_hash && report.delivery.current.hash_matches);
      assert(report.delivery.current.run_id_matches_version);
      assert.equal(report.delivery.recorded.slot, 'present');
      assert.equal(report.delivery.current.slot, 'missing');
      assert.equal(report.delivery.current.method, 'POST');
      assert.equal(report.delivery.current.raw, false);
      assert.deepEqual(report.delivery.current.inventory.other_entries, [
        {kind: 'binary', field: 'kind', hash_matches: true, size_matches: true, version_matches: true},
      ]);
      await page.wait(() => document.querySelector('.eval-delivery')?.textContent.includes('binary 与本次程序的 SHA-256 一致') &&
        document.querySelector('.eval-delivery').textContent.includes('无法确认执行侧'),
        'the public binary alone cannot attest to the runner package');
      assert(!report.check.loop_verified && !report.check.graded && !report.check.verified);
      assert.equal(result.arms[0].stats.graded, 0);
      assert.equal((await api(lateMock, '/_mock/status')).run_posts, 1);
      for (const value of [id, result.spec.model, result.spec.eval_set, 'attempt_id', 'evaluation_id', 'version_id',
                            result.arms[0].version, 'private mock answer', 'private-model', 'private-file', 'private-filename',
                            ...result.experiment.tasks]) assert(!json.includes(value), 'Execution export must omit internal data');
      await page.shot('13-execution-check.png');
      await page.click('#launch-back');
      await page.wait(() => !document.querySelector('#experiment-start').disabled, 'launch a fresh version');
      await page.click('#experiment-start');
      await page.wait(() => document.querySelector('#eval-job-status').textContent === '未提交到平台',
        'a new binary alone still cannot attest to the runner package');
      const versions = await api(lateMock, '/api/versions');
      assert.equal(versions.length, 2);
      assert.notEqual(versions[0].file_sha256, versions[1].file_sha256);
      const counts = await api(lateMock, '/_mock/status');
      assert.equal(counts.upload_posts, 2);
      assert.equal(counts.run_posts, 1);
    });
    await check(15, async () => {
      await page.close();
      await stop(portal.service);
      const fileMock = await mockAt('no-versions,file-only', false);
      portal = await portalAt(work, 0, fileMock);
      page = await browser.page(portal.address + '/#launch');
      await selectQuick(page);
      await page.wait(() => document.querySelectorAll('#experiment-preview code').length === 1 &&
        !document.querySelector('#experiment-start').disabled, 'preflight check ready');
      await page.click('#experiment-start');
      const state = await until(async () => {
        const status = await api(fileMock, '/_mock/status');
        return status.upload_posts > 0 && status;
      }, 'binary uploaded', 60000);
      await page.wait(() => document.querySelector('.eval-delivery')?.textContent.includes('产物清单为空') &&
        Boolean(document.querySelector('.eval-execution-save')), 'explain the missing slot before dispatch');
      assert.equal(state.upload_posts, 1);
      assert.equal((await api(fileMock, '/_mock/status')).run_posts, 0);
      assert(!await page.evaluate(() => Boolean(document.querySelector('.eval-read-again'))));
      assert.equal(await page.evaluate(() => document.querySelector('#eval-job-status').textContent), '未提交到平台');
      assert(!await page.evaluate(() => document.querySelector('#eval-job').textContent.includes('重新分析')));
      const folder = join(work, 'preflight');
      await mkdir(folder);
      await browser.send('Browser.setDownloadBehavior', {behavior: 'allow', downloadPath: folder});
      await page.click('.eval-execution-save');
      const diagnostic = JSON.parse(await until(() => readFile(join(folder, 'ases-execution.json'), 'utf8')
        .catch(error => { if (error.code !== 'ENOENT') throw error; }), 'blocked upload evidence'));
      assert(diagnostic.delivery.recorded.blocked);
      assert(diagnostic.check.preflight_blocked && !diagnostic.check.submitted && !diagnostic.check.analysis_ok);
      assert.equal(diagnostic.delivery.recorded.inventory.total, 0);
      assert.equal(diagnostic.delivery.current.inventory.total, 0);
      await browser.send('Browser.setDownloadBehavior', {behavior: 'allow', downloadPath: join(work, 'downloads')});
      const counters = await api(fileMock, '/_mock/status');
      assert.equal(counters.upload_posts, 1);
      assert.equal(counters.run_posts, 0);
      await page.shot('14-preflight-check.png');
    });
    await check(16, async () => {
      await page.close();
      await stop(portal.service);
      const paired = await mockAt('no-versions', false);
      portal = await portalAt(work, 0, paired);
      page = await browser.page(portal.address + '/#launch');
      await page.wait(() => document.querySelector('#experiment-total').textContent.includes('共 2 次作答') &&
        !document.querySelector('#experiment-start').disabled, 'the two-arm plan');
      assert.equal(await page.evaluate(() => document.querySelector('#experiment-recipe').value), 'smoke');
      assert.equal((await api(paired, '/_mock/status')).run_posts, 0);
      await page.screenshot('15-paired.png', '#experiment-builder');
      await page.click('#experiment-start');
      const id = await until(async () => (await api(portal.address, '/api/jobs')).jobs
        .find(row => row.experiment_key === 'smoke')?.id, 'the paired job', 45000);
      const job = await until(async () => {
        const result = await api(portal.address, '/api/jobs/' + id);
        return result.diagnosis.status === 'ready' && result;
      }, 'the matched results', 90000);
      assert.equal((await api(paired, '/_mock/status')).run_posts, 2);
      assert.deepEqual(job.experiment.arms.map(a => a.window), [200000, 1000000]);
      const [item] = job.experiment_metrics.comparisons;
      assert.equal(item.pairs, 1);
      assert.equal(item.single_task.arms[0].tokens, 1804);
      assert.equal(item.single_task.arms[1].tool_calls, 8);
      assert.equal(item.time_ratio, 1);
      assert.equal(item.token_ratio, 1);
      await page.visible('#experiment-feedback');
      await page.wait(() => document.querySelector('.eval-plans')?.querySelectorAll('tbody tr').length === 2 &&
        document.querySelector('.eval-plans').textContent.includes('35 秒') &&
        document.querySelector('#eval-job').textContent.includes('作答时间重叠'), 'one-task result table');
      await page.shot('16-paired-report.png');
      await page.click('[data-key="paired-usage"] summary');
      await page.wait(() => document.querySelector('[data-key="paired-usage"] tbody').innerText.includes('284'),
        'output tokens from the two traces');
      await page.click('#experiment-feedback');
      const json = await until(() => readFile(join(work, 'downloads', 'ases-feedback-smoke.json'), 'utf8')
        .catch(error => { if (error.code !== 'ENOENT') throw error; }), 'paired feedback');
      const summary = JSON.parse(json).comparisons[0].single_task;
      assert.deepEqual(summary, item.single_task);
      // Separate registrations have different start timestamps, even on the mock platform.
      assert(summary.overlap_seconds > 0 && summary.overlap_seconds <= 35);
      assert(Math.abs(summary.span_seconds + summary.overlap_seconds - 70) < 1e-6);
      for (const secret of [id, job.spec.model, job.spec.eval_set, 'evaluation_id', 'attempt_id', ...job.experiment.tasks]) {
        assert(!json.includes(secret), 'Paired feedback must omit internal identifiers');
      }
    });
    await check(17, async () => {
      await page.close();
      await stop(portal.service);
      const stage = join(work, 'delivery-state');
      await writeFile(stage, 'none');
      const fixture = launch(python, ['scripts/e2e/eval_delivery_mock.py', stage], localEnv);
      const address = await until(() => {
        checkAlive(fixture, 'Binary-only version service');
        return fixture.stdout.trim() || false;
      }, 'the binary-only service');
      portal = await portalAt(work, 0, address);
      page = await browser.page(portal.address + '/#launch');
      await page.wait(() => document.querySelector('#experiment-total').textContent.includes('共 2 次作答') &&
        !document.querySelector('#experiment-start').disabled, 'the paired experiment');
      await page.click('#experiment-start');
      await until(() => page.evaluate(() => Boolean(document.querySelector('#eval-recheck-pair'))),
        'the blocked pair', 60000);
      assert.equal(await page.evaluate(() => document.querySelector('#eval-job-status').textContent), '未提交到平台');
      assert(await page.evaluate(() => document.querySelector('#eval-job').textContent.includes('theseus_sync')));
      assert.equal(await page.evaluate(() => document.querySelector('#eval-retry-pair').textContent), '用原版本提交两组');
      assert(!await page.evaluate(() => Boolean(document.querySelector('#experiment-feedback'))));
      const versions = await api(address, '/api/versions');
      assert.equal(versions.length, 2);
      for (const [step, count] of [['none', 0], ['first', 1], ['invalid', 0], ['both', 2]]) {
        await writeFile(stage, step);
        await page.click('#eval-recheck-pair');
        await until(() => page.evaluate(n => document.querySelector('#eval-job').textContent
          .includes('清单可核实的 CLI ' + n + ' / 2'), count), 'matching CLI count ' + count);
        if (step === 'none') {
          await page.shot('17-paired-delivery.png');
          await page.click('.eval-delivery-save');
          const json = await until(() => readFile(join(work, 'downloads', 'ases-paired-delivery.json'), 'utf8')
            .catch(error => { if (error.code !== 'ENOENT') throw error; }), 'paired delivery evidence');
          const report = JSON.parse(json);
          assert.deepEqual(report.arms.map(a => a.opencode), ['scout', 'native']);
          assert(report.arms.every(a => a.recorded.implicit_kind && a.current.inventory.current_cli === 0 &&
            a.current.inventory.other_entries[0].hash_matches && !a.verified));
          for (const forbidden of ['version_id', 'evaluation_id', address, ...versions.map(v => v.label)])
            assert(!json.includes(forbidden), 'Delivery report must omit internal identifiers');
        }
      }
      assert.deepEqual(await api(address, '/_mock/status'), {ready: true, upload_posts: 2, run_posts: 0});
      assert.equal(await page.evaluate(() => document.querySelector('#eval-job-status').textContent), '未提交到平台');
      await writeFile(stage, 'auto');
      await page.click('#eval-retry-pair');
      await until(async () => (await api(address, '/_mock/status')).run_posts === 4, 'the explicit relaunch', 60000);
      assert.deepEqual(await api(address, '/_mock/status'), {ready: true, upload_posts: 4, run_posts: 4});
      assert.deepEqual(await api(address, '/api/versions'), versions);
      const runs = await api(address, '/api/runs');
      assert.equal(runs.length, 2);
      assert.deepEqual(runs.map(r => r.version_label).sort(), versions.map(v => v.label).sort());
      assert(runs.every(r => r.tasks_subset.length === 1 && r.tasks_subset[0] === 'expr-try-catch-errors'));
      const retry = await until(async () => {
        const rows = await api(portal.address, '/api/jobs');
        const job = await api(portal.address, '/api/jobs/' + rows.jobs[0].id);
        return job.delivery_retry && job.arms.every(a => a.rounds[0].evaluation_id) && job;
      }, 'both accepted versions');
      assert(retry.arms.every(a => a.rounds[0].delivery.sync_retry));
      assert.deepEqual(retry.arms.map(a => a.rounds[0].delivery.sync_status).sort(), ['confirmed', 'not_reported']);
      await page.wait(() => document.querySelector('#eval-job').textContent.includes('平台已接收，未返回同步状态') &&
        document.querySelector('#eval-job').textContent.includes('补传后同步成功'), 'distinguish receipt from acceptance');
      await until(() => page.evaluate(ids => ids.every(id => document.querySelector('.eval-plans').textContent
        .includes('平台编号 ' + id)), retry.arms.map(a => a.rounds[0].evaluation_id)), 'the two accepted run IDs');
      await page.close();
      await writeFile(stage, 'broken');
      page = await browser.page(portal.address + '/#launch');
      await page.wait(() => document.querySelector('#experiment-total').textContent.includes('共 2 次作答') &&
        !document.querySelector('#experiment-start').disabled, 'the second paired experiment');
      await page.click('#experiment-start');
      await until(() => page.evaluate(() => Boolean(document.querySelector('#eval-repair-script'))),
        'two rejections after re-upload', 60000);
      const stuck = await api(address, '/_mock/status');
      assert.equal(stuck.run_posts, 8);
      await page.click('#eval-repair-script');
      const script = await until(() => readFile(join(work, 'downloads', 'eval_cli_repair.py'), 'utf8')
        .catch(error => { if (error.code !== 'ENOENT') throw error; }), 'controller script');
      const blockedVersions = (await api(address, '/api/versions')).filter(v => !versions.some(old => old.id === v.id));
      assert.equal(blockedVersions.length, 2);
      assert(blockedVersions.every(v => script.includes(v.file_sha256)));
      assert(versions.every(v => !script.includes(v.file_sha256)));
      assert(!script.includes(token) && !script.includes(address) && !script.includes('expr-try-catch-errors'));
      assert.deepEqual(await api(address, '/_mock/status'), stuck);
      await page.shot('18-controller-repair.png');
      await writeFile(stage, 'fixed');
      await page.click('#eval-retry-pair');
      await until(async () => (await api(address, '/api/runs')).length === 4, 'the restored pair');
      assert.deepEqual(await api(address, '/_mock/status'), {...stuck, run_posts: 10});
    });
    await check(18, async () => {
      await page.close();
      await stop(portal.service);
      const stage = join(work, 'controller-state');
      await writeFile(stage, 'broken');
      const fixture = launch(python, ['scripts/e2e/eval_delivery_mock.py', stage], localEnv);
      const address = await until(() => fixture.stdout.trim() || false, 'the controller fixture');
      portal = await portalAt(work, 0, address, stage);
      page = await browser.page(portal.address + '/#launch');
      await page.wait(() => document.querySelector('#experiment-preview').textContent.includes('已开启控制机自动补包'),
        'automatic verification in preview');
      await page.click('#experiment-start');
      await until(async () => (await api(address, '/_mock/status')).run_posts === 2, 'the first verified pair', 60000);
      assert.equal((await api(address, '/_mock/status')).upload_posts, 2);
      await page.wait(() => document.querySelector('#eval-job').textContent.includes('已自动补包并核验下载'),
        'the repair receipt');
      await page.close();
      await stop(portal.service);
      await writeFile(stage, 'broken');
      portal = await portalAt(work, 0, address);
      page = await browser.page(portal.address + '/#launch');
      await page.wait(() => !document.querySelector('#experiment-start').disabled, 'a manual launch');
      await page.click('#experiment-start');
      await until(() => page.evaluate(() => Boolean(document.querySelector('#eval-repair-script'))),
        'a saved, rejected pair', 60000);
      const before = await api(address, '/_mock/status');
      await page.close();
      await stop(portal.service);
      portal = await portalAt(work, 0, address, stage);
      page = await browser.page(portal.address + '/#launch');
      await page.visible('#launch-jobs .launch-history-item');
      await page.click('#launch-jobs .launch-history-item');
      await page.wait(() => document.querySelector('#eval-retry-pair')?.textContent === '自动补包并按原版本提交',
        'the repair-and-submit action');
      assert.deepEqual(await api(address, '/_mock/status'), before);
      await page.click('#eval-retry-pair');
      await until(async () => (await api(address, '/_mock/status')).run_posts === before.run_posts + 2,
        'two accepted runs from existing versions', 60000);
      assert.equal((await api(address, '/_mock/status')).upload_posts, before.upload_posts);
    });
  } finally {
    if (browser) {
      await browser.send('Browser.close').catch(() => {});
      browser.socket.close();
    }
    await Promise.allSettled(children.map(stop));
    await rm(work, {recursive: true, force: true});
  }
}

try {
  await main();
} catch (error) {
  process.exitCode = 1;
  console.error(String(error.message).replaceAll(token, '[redacted]'));
} finally {
  console.log('| Step | Check | Result | Detail |');
  console.log('| --- | --- | --- | --- |');
  for (const {step, description, result, detail} of checks) {
    console.log(`| ${step} | ${description} | ${result} | ${detail.replaceAll('|', '/')} |`);
  }
}
