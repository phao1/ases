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
  ['H', 'A second ASES launch reuses the uploaded program'],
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

async function mockAt(faults = '') {
  const service = launch(python, ['-m', 'ases', 'eval', 'mock-server', '--port', '0',
    '--speed', '2', '--auth-token', token], {...localEnv, ASES_EVAL_MOCK_FAULTS: faults});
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

async function portalAt(work, port = 0) {
  const service = launch(python, ['-m', 'ases', 'portal', 'serve', '--port', String(port),
    '--jobs-dir', join(work, 'comparisons'), '--models-file', join(work, 'models.json'),
    '--env-file', join(work, 'unused-env-file')], localEnv);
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
      await page.click('#tab-launch');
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
      await page.wait(() => document.querySelectorAll('#eval-job-rounds tbody tr').length === 2 &&
        document.querySelector('#eval-job-rounds').textContent.includes('判题完成'), 'per-task results and events');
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
      await page.click('#tab-launch');
      await page.visible(formSelector('eval_set'));  // a connected platform opens by itself
      await page.click('#eval-connection summary');
      await page.wait(() => document.querySelector('#eval-connection-source').textContent.includes('本机保存'),
        'the saved connection source');
      assert.equal(await page.evaluate(() => document.querySelector('#eval-connection-form [name="credential"]').value), '');
      await page.click('#launch-jobs .launch-history-item');
      await page.wait(() => document.querySelectorAll('#eval-job-rounds tbody tr').length === 2, 'results after restart');
      const result = await api(portal.address, '/api/jobs/' + jobId + '/report');
      assert(result.finished_at && result.can_sync && result.rounds.length === 2);
    });

    await check(6, async () => {
      asesMock = await mockAt('no-versions');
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
      await page.wait(version => document.querySelector('#eval-job-status').textContent.includes(`ASES（${version}）`) &&
        document.querySelector('#eval-job-progress [aria-current="step"]')?.textContent === '已完成' &&
        document.querySelector('#eval-job-rounds tbody tr')?.firstElementChild.textContent === 'pro-v2-py-01',
        'the ASES program, finished step and task short ID', asesJob.spec.version);
    });

    await check(7, async () => {
      await page.click('#eval-start');
      const launch = await until(async () => (await api(portal.address, '/api/jobs')).jobs
        .find(row => row.id !== jobId && row.id !== asesJob.id), 'the next ASES job');
      const result = await until(async () => {
        const job = await api(portal.address, '/api/jobs/' + launch.id);
        return job.finished_at && job;
      }, 'the second ASES job to finish', 45000);
      assert.equal(result.status, 'done');
      assert.equal(result.spec.version, asesJob.spec.version);
      const counts = await api(asesMock, '/_mock/status', mockHeaders);
      assert.equal(counts.run_posts, 2);
      assert.equal(counts.upload_posts, 1);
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
