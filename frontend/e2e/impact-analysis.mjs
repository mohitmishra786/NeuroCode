/**
 * Phase 5 Change Impact Analysis browser automation.
 *
 * Boots disposable Dockerized Neo4j + uvicorn + Vite dev server, indexes a
 * throwaway copy of backend/tests/fixtures/impact_pkg, and drives Chromium
 * through the full impact analysis acceptance flow:
 *
 *  1. Expand repository.py and select repository.py::fetch
 *  2. Analyze CALLS impact at depth 1 and verify exact direct caller + callee
 *  3. Switch to depth 2 and verify indirect callers + potentially affected test
 *  4. Navigate a path node via focusNode
 *  5. Change a caller on disk -> live update invalidates & refreshes to rev 2
 *  6. Clear analysis and verify explorer remains usable
 *  7. Eight nested functions report omitted dependents; a function with no
 *     CALLS edges reports that none were found
 */

import { chromium } from 'playwright';
import { execSync, spawn } from 'node:child_process';
import { mkdirSync, readFileSync, rmSync, writeFileSync, openSync } from 'node:fs';
import { setTimeout as sleep } from 'node:timers/promises';

const ROOT = new URL('../..', import.meta.url).pathname;
const BACKEND = `${ROOT}backend`;
const FRONTEND = `${ROOT}frontend`;
const WORK = '/tmp/neurocode-e2e-impact/pkg';
const API_PORT = 48290;
const VITE_PORT = 5299;
const NEO4J_PORT = 48291;
const CONTAINER = 'neurocode-e2e-impact';
const API = `http://127.0.0.1:${API_PORT}`;

const children = [];
let failures = 0;

function sh(cmd) {
  execSync(cmd, { stdio: ['ignore', 'ignore', 'pipe'] });
}

async function waitHttp(url, check, timeoutMs = 120000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const res = await fetch(url);
      if (res.ok && (check === undefined || (await check(res)))) return;
    } catch { /* retry */ }
    await sleep(500);
  }
  throw new Error(`timeout waiting for ${url}`);
}

function check(name, condition, detail = '') {
  if (condition) {
    console.log(`  PASS ${name}`);
  } else {
    failures += 1;
    console.log(`  FAIL ${name} ${detail}`);
  }
}

async function focusCanvasNode(page, id) {
  await page.evaluate((nodeId) => {
    const wrapper = document.querySelector(`.react-flow__node[data-id="${nodeId}"]`);
    if (!wrapper) throw new Error(`node not rendered: ${nodeId}`);
    const target = wrapper.querySelector('.circle-node') ?? wrapper;
    (/** @type {HTMLElement} */ (target)).focus();
  }, id);
}

async function expandViaKeyboard(page, id, childSelector) {
  for (let attempt = 0; attempt < 5; attempt += 1) {
    await focusCanvasNode(page, id);
    await page.keyboard.press('e');
    try {
      await page.waitForSelector(childSelector, { timeout: 3000 });
      return;
    } catch { /* retry */ }
  }
  await page.waitForSelector(childSelector, { timeout: 15000 });
}

async function selectViaKeyboard(page, id) {
  for (let attempt = 0; attempt < 5; attempt += 1) {
    await focusCanvasNode(page, id);
    await page.keyboard.press('Enter');
    const selected = await page.evaluate(() => {
      const el = document.querySelector('.react-flow__node.selected');
      return el ? el.getAttribute('data-id') : null;
    });
    if (selected === id) return;
    await sleep(300);
  }
  throw new Error(`selection failed for ${id}`);
}

async function main() {
  rmSync(WORK, { recursive: true, force: true });
  mkdirSync(WORK, { recursive: true });
  execSync(`cp -r "${BACKEND}/tests/fixtures/impact_pkg/." "${WORK}/"`);
  writeFileSync(`${WORK}/library.py`, 'def helper() -> int:\n    return 1\n');
  let deepSource = 'from library import helper\n';
  for (let i = 0; i < 8; i += 1) {
    deepSource += `${'    '.repeat(i)}def f${i}():\n`;
  }
  deepSource += `${'    '.repeat(8)}return helper()\n`;
  writeFileSync(`${WORK}/deep.py`, deepSource);
  writeFileSync(`${WORK}/isolated.py`, 'def alone() -> None:\n    return None\n');
  writeFileSync(
    `${WORK}/repository.py`,
    'from database import read\n\n\ndef fetch() -> str:\n    value = read()\n    label = "fetched"\n    return value\n\n\ndef unrelated_sibling() -> str:\n    return "sibling"\n',
  );
  const projectKey = 'e2e-impact';
  const scoped = (rel) => `${projectKey}::${rel}`;

  sh(`docker rm -f ${CONTAINER} 2>/dev/null || true`);
  sh(
    `docker run -d --rm --name ${CONTAINER} -p 127.0.0.1:${NEO4J_PORT}:7687 ` +
      `-e NEO4J_AUTH=neo4j/e2epassword neo4j:5.26-community`,
  );

  const env = {
    ...process.env,
    NEO4J_URI: `bolt://127.0.0.1:${NEO4J_PORT}`,
    NEO4J_USER: 'neo4j',
    NEO4J_PASSWORD: 'e2epassword',
    NEO4J_DATABASE: 'neo4j',
    ENVIRONMENT: 'development',
    API_ALLOWED_PARSE_PATHS: '/tmp/neurocode-e2e-impact',
    WATCHER_DEBOUNCE_DELAY_MS: '300',
    API_CORS_ORIGINS: `["http://localhost:${VITE_PORT}", "http://127.0.0.1:${VITE_PORT}"]`,
  };

  const net = await import('node:net');
  const boltDeadline = Date.now() + 90000;
  for (;;) {
    const open = await new Promise((resolve) => {
      const socket = net.createConnection({ host: '127.0.0.1', port: NEO4J_PORT });
      socket.once('connect', () => { socket.destroy(); resolve(true); });
      socket.once('error', () => resolve(false));
    });
    if (open || Date.now() > boltDeadline) break;
    await sleep(1500);
  }

  const backendLogFd = openSync('/tmp/neurocode-e2e-impact-backend.log', 'w');
  const server = spawn(`${BACKEND}/.venv/bin/uvicorn`, [
    'api.main:app', '--host', '127.0.0.1', '--port', String(API_PORT),
  ], { cwd: BACKEND, env, stdio: ['ignore', backendLogFd, backendLogFd] });
  children.push(server);

  try {
    await waitHttp(`${API}/health`, async (res) => (await res.json()).neo4j === 'connected');
  } catch (error) {
    console.log('backend failed to become healthy; log tail:');
    console.log(readFileSync('/tmp/neurocode-e2e-impact-backend.log', 'utf8').slice(-1500));
    throw error;
  }

  const parse = await (await fetch(`${API}/graph/parse`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ path: WORK, project: projectKey }),
  })).json();
  if (parse.modules_parsed !== 19) {
    throw new Error(`unexpected module count: ${parse.modules_parsed}`);
  }

  const vite = spawn('npm', ['run', 'dev', '--', '--port', String(VITE_PORT), '--strictPort'], {
    cwd: FRONTEND,
    env: { ...process.env, VITE_API_URL: API },
    stdio: 'ignore',
    shell: true,
  });
  children.push(vite);
  await waitHttp(`http://127.0.0.1:${VITE_PORT}/`);

  const browser = await chromium.launch();
  const page = await browser.newPage();
  const consoleErrors = [];
  page.on('console', (msg) => {
    if (msg.type() === 'error') consoleErrors.push(msg.text());
  });
  page.on('requestfailed', (req) => {
    const reason = req.failure()?.errorText ?? '';
    if (reason === 'net::ERR_ABORTED') return;
    consoleErrors.push(`net-fail ${req.url()} ${reason}`);
  });

  await page.goto(`http://127.0.0.1:${VITE_PORT}/`);
  await page.waitForSelector('.react-flow__node', { timeout: 15000 });
  await page.addStyleTag({ content: '.react-flow__controls { display: none !important; }' });

  // Wait for Live WebSocket connection before testing live updates.
  await page.waitForSelector('.connection-status.connected', { timeout: 15000 });

  // 1. Expand repository.py and select repository.py::fetch
  await expandViaKeyboard(
    page,
    scoped('repository.py'),
    `.react-flow__node[data-id="${scoped('repository.py::fetch')}"]`,
  );
  await selectViaKeyboard(page, scoped('repository.py::fetch'));

  // 2. Analyze impact, filter to CALLS-only, depth 1 -> exact depth-1 results
  await page.click('.impact-panel button.impact-btn-primary');
  await page.waitForSelector('.impact-results', { timeout: 10000 });

  // Filter to CALLS only (toggle IMPORTS and INHERITS off)
  await page.click('.impact-rel-filters button:has-text("IMPORTS")');
  await page.click('.impact-rel-filters button:has-text("INHERITS")');
  await page.selectOption('#impact-depth-select', '1');
  await page.waitForFunction(
    () =>
      !document.querySelector('.impact-loading') &&
      document.querySelector('[aria-label="Direct Callers / Dependents"]') !== null &&
      !document.querySelector('[aria-label="Indirect Callers / Dependents"]'),
    null,
    { timeout: 10000 },
  );

  const depth1DirectIds = await page.evaluate(() =>
    [...document.querySelectorAll('[aria-label="Direct Callers / Dependents"] .impact-item')]
      .map((el) => el.getAttribute('data-node-id')),
  );
  const depth1OutgoingIds = await page.evaluate(() =>
    [...document.querySelectorAll('[aria-label="Outgoing Dependencies"] .impact-item')]
      .map((el) => el.getAttribute('data-node-id')),
  );
  check(
    'depth-1 CALLS returns exact direct caller (service.run) and callee (database.read)',
    JSON.stringify(depth1DirectIds) === JSON.stringify([scoped('service.py::run')]) &&
      JSON.stringify(depth1OutgoingIds) === JSON.stringify([scoped('database.py::read')]),
    `direct=${JSON.stringify(depth1DirectIds)} out=${JSON.stringify(depth1OutgoingIds)}`,
  );

  // 3. Switch to depth 2 -> surface controller.handle + tests/test_service.py::test_run
  await page.selectOption('#impact-depth-select', '2');
  await page.waitForSelector('[aria-label="Indirect Callers / Dependents"]', { timeout: 10000 });

  const depth2IndirectIds = await page.evaluate(() =>
    [...document.querySelectorAll('[aria-label="Indirect Callers / Dependents"] .impact-item')]
      .map((el) => el.getAttribute('data-node-id')),
  );
  const testIds = await page.evaluate(() =>
    [...document.querySelectorAll('[aria-label="Potentially Affected Tests"] .impact-item')]
      .map((el) => el.getAttribute('data-node-id')),
  );
  const panelText = await page.locator('.impact-panel').innerText();
  check(
    'depth-2 CALLS returns exact indirect callers (controller.handle, test_run) and excludes unrelated',
    JSON.stringify(depth2IndirectIds) === JSON.stringify([
      scoped('controller.py::handle'),
      scoped('tests/test_service.py::test_run'),
    ]) &&
      JSON.stringify(testIds) === JSON.stringify([scoped('tests/test_service.py::test_run')]) &&
      !panelText.includes('unrelated'),
    `indirect=${JSON.stringify(depth2IndirectIds)} tests=${JSON.stringify(testIds)}`,
  );

  const hasTargetHighlight = await page.evaluate(
    (id) => document.querySelector(`.react-flow__node[data-id="${id}"] .circle-node.impact-target`) !== null,
    scoped('repository.py::fetch'),
  );
  check('graph target highlight applied', hasTargetHighlight);

  // 4. Navigate a path step -> focusNode selects controller.py::handle
  await page.click(
    `[aria-label="Indirect Callers / Dependents"] .impact-path-node:has-text("controller.py::handle")`,
  );
  await page.waitForFunction(
    (id) => document.querySelector('.react-flow__node.selected')?.getAttribute('data-id') === id,
    scoped('controller.py::handle'),
    { timeout: 10000 },
  );
  check('clicking path node navigates graph selection via focusNode', true);

  // 5. Modify a caller on disk -> live update invalidates & refreshes to rev 2
  writeFileSync(
    `${WORK}/controller.py`,
    `${readFileSync(`${WORK}/controller.py`, 'utf8')}\n\ndef second_handle() -> str:\n    return run()\n`,
  );
  await page.waitForFunction(
    (newCallerId) =>
      document.querySelector('.impact-revision-badge')?.textContent?.includes('rev 2') &&
      document.querySelector(`[aria-label="Indirect Callers / Dependents"] .impact-item[data-node-id="${newCallerId}"]`) !== null,
    scoped('controller.py::second_handle'),
    { timeout: 20000 },
  );
  check('live caller change invalidates and displays revised rev 2 results', true);

  // 6. Clear analysis and verify explorer remains usable
  await page.click('.impact-panel button:has-text("Clear")');
  await page.waitForFunction(
    () => !document.querySelector('.impact-results') && document.querySelectorAll('.circle-node.impact-highlighted').length === 0,
    null,
    { timeout: 5000 },
  );

  // Module selection: the caller, the owned function, and the module, once.
  await selectViaKeyboard(page, scoped('repository.py'));
  await page.click('.impact-panel button.impact-btn-primary');
  const ownerIncoming =
    'service.py::run —[CALLS]→ repository.py::fetch ←[CONTAINS]— repository.py';
  const ownerOutgoing =
    'repository.py —[CONTAINS]→ repository.py::fetch —[CALLS]→ database.py::read';
  await page.getByRole('group', { name: ownerIncoming, exact: true }).waitFor({ timeout: 10000 });
  await page.getByRole('group', { name: ownerOutgoing, exact: true }).waitFor({ timeout: 10000 });
  const ownerNodes = await page.getByRole('group', { name: ownerIncoming, exact: true })
    .locator('.impact-path-node')
    .evaluateAll((els) => els.map((el) => el.getAttribute('title')));
  check(
    'module path shows run calls fetch and repository owns fetch',
    JSON.stringify(ownerNodes) === JSON.stringify([
      scoped('service.py::run'),
      scoped('repository.py::fetch'),
      scoped('repository.py'),
    ]),
    JSON.stringify(ownerNodes),
  );

  await selectViaKeyboard(page, scoped('database.py'));
  const infoHeader = await page.locator('.node-info-name').innerText();
  check('clear removes analysis and explorer remains usable', infoHeader === 'database', infoHeader);

  await selectViaKeyboard(page, scoped('deep.py'));
  await page.click('.impact-panel button.impact-btn-primary');
  await page.getByText(/some dependents may be missing/i).waitFor({ timeout: 10000 });
  check(
    'truncated nested ownership does not claim there are no dependents',
    (await page.getByText(/No statically reachable dependents or dependencies found/i).count()) === 0,
  );

  await expandViaKeyboard(
    page,
    scoped('isolated.py'),
    `.react-flow__node[data-id="${scoped('isolated.py::alone')}"]`,
  );
  await selectViaKeyboard(page, scoped('isolated.py::alone'));
  await page.click('.impact-panel button.impact-btn-primary');
  await page.getByText(/No statically reachable dependents or dependencies found/i).waitFor({
    timeout: 10000,
  });
  check(
    'complete empty CALLS result does not claim omitted dependents',
    (await page.getByText(/some dependents may be missing/i).count()) === 0,
  );

  async function settledViewport() {
    let previous = '';
    for (let attempt = 0; attempt < 15; attempt += 1) {
      const current = await page.evaluate(() =>
        document.querySelector('.react-flow__viewport')?.getAttribute('style') ?? '',
      );
      if (current && current === previous) return current;
      previous = current;
      await sleep(200);
    }
    return previous;
  }

  const impactBeforeSource = await page.locator('.impact-panel').innerText();
  const viewportBefore = await settledViewport();
  await page.locator('.node-info-panel').getByRole('button', { name: 'View source' }).click();
  await page.locator('.source-code').waitFor({ timeout: 10000 });
  const aloneSource = await page.locator('.source-code').innerText();
  const viewportAfter = await settledViewport();
  const impactAfterSource = await page.locator('.impact-panel').innerText();
  check(
    'source shows alone()',
    aloneSource.includes('def alone') && aloneSource.includes('return None'),
    aloneSource,
  );
  check(
    'opening source keeps the viewport',
    viewportAfter === viewportBefore,
    `before=${viewportBefore} after=${viewportAfter}`,
  );
  check(
    'opening source keeps the impact result',
    impactAfterSource === impactBeforeSource,
    `before=${JSON.stringify(impactBeforeSource)} after=${JSON.stringify(impactAfterSource)}`,
  );
  await page.keyboard.press('Escape');
  await page.waitForFunction(() => document.querySelector('.source-panel') === null);

  await selectViaKeyboard(page, scoped('repository.py::fetch'));
  const sourceResponse = page.waitForResponse(
    (response) => response.url().includes('/graph/source/') && response.ok(),
  );
  await page.locator('.node-info-panel').getByRole('button', { name: 'View source' }).click();
  const opened = await sourceResponse;
  check(
    'source response is not stored by the browser cache',
    opened.headers()['cache-control'] === 'no-store',
    opened.headers()['cache-control'] ?? '',
  );
  await page.locator('.source-code').waitFor();
  const fetchSource = await page.locator('.source-code').innerText();
  check(
    'source shows the multiline fetch body',
    fetchSource.includes('def fetch') &&
      fetchSource.includes('value = read()') &&
      fetchSource.includes('label = "fetched"'),
    fetchSource,
  );

  writeFileSync(
    `${WORK}/repository.py`,
    readFileSync(`${WORK}/repository.py`, 'utf8').replace('label = "fetched"', 'label = "refreshed"'),
  );
  await page.waitForFunction(
    () => {
      const code = document.querySelector('.source-code');
      const refresh = [...document.querySelectorAll('.source-panel button')]
        .some((button) => button.textContent?.includes('Refresh source'));
      return code?.textContent?.includes('refreshed') || refresh;
    },
    null,
    { timeout: 20000 },
  );
  if (!(await page.locator('.source-code').count()) ||
      !(await page.locator('.source-code').innerText()).includes('refreshed')) {
    await page.locator('.source-panel').getByRole('button', { name: 'Refresh source' }).click();
  }
  await page.waitForFunction(
    () => document.querySelector('.source-code')?.textContent?.includes('refreshed'),
    null,
    { timeout: 10000 },
  );
  check('source refreshes after the edit commits', true);

  writeFileSync(
    `${WORK}/repository.py`,
    'from database import read\n\n\ndef unrelated_sibling() -> str:\n    return "sibling"\n',
  );
  await page.waitForFunction(
    () => {
      const panel = document.querySelector('.source-panel');
      const text = panel?.textContent ?? '';
      return text.includes('not in the index') || text.includes('not available') || text.includes('no source');
    },
    null,
    { timeout: 20000 },
  );
  check('removing the symbol clears the open excerpt', true);

  const criticalErrors = consoleErrors.filter(
    (e) => !e.includes('Failed to load resource') || !e.includes('404'),
  );
  check('no unexpected browser console errors', criticalErrors.length === 0, criticalErrors.join(' | '));

  await browser.close();
  server.kill('SIGINT');
  vite.kill();
  sh(`docker rm -f ${CONTAINER} 2>/dev/null || true`);

  console.log('');
  if (failures > 0) {
    console.log(`IMPACT E2E FAILED: ${failures} failing check(s)`);
    process.exit(1);
  }
  console.log('IMPACT E2E: ALL CHECKS PASSED');
}

main().catch((error) => {
  console.error('IMPACT E2E ERROR:', error);
  for (const child of children) {
    try { child.kill('SIGINT'); } catch { /* ignore */ }
  }
  try { execSync(`docker rm -f ${CONTAINER} 2>/dev/null || true`); } catch { /* ignore */ }
  process.exit(1);
});
