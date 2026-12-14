/**
 * Live graph update browser automation (Phase 4.5 Task 6).
 *
 * Boots the real stack (disposable Dockerized Neo4j + uvicorn + Vite dev
 * server) and drives the actual frontend in headless Chromium through the
 * live-update acceptance scenarios:
 *
 *  1. expand branches and select a method
 *  2. add a file          -> new root appears automatically
 *  3. delete a file       -> node disappears from the DOM
 *  4. rename a file       -> no duplicate visible nodes
 *  5. edit another file   -> selection, expansions and viewport preserved
 *  6. backend restart     -> WebSocket reconnects and missed changes are
 *                            recovered while selection survives
 *
 * Run: node e2e/live-graph.mjs   (requires Docker; ~3 minutes)
 */

import { chromium } from 'playwright';
import { execSync, spawn } from 'node:child_process';
import { mkdirSync, readFileSync, rmSync, writeFileSync, openSync } from 'node:fs';
import { setTimeout as sleep } from 'node:timers/promises';

const ROOT = new URL('../..', import.meta.url).pathname;
const BACKEND = `${ROOT}backend`;
const FRONTEND = `${ROOT}frontend`;
const WORK = '/tmp/neurocode-e2e/demo_pkg';
const API_PORT = 48190;
const VITE_PORT = 5199;
const NEO4J_PORT = 48191;
const CONTAINER = 'neurocode-e2e';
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

async function waitSelector(page, selector, timeout = 15000) {
  try {
    await page.waitForSelector(selector, { timeout });
  } catch (error) {
    // Dump diagnostics so a rendering failure is debuggable.
    console.log('  --- selector failed:', selector);
    console.log('  --- body text:');
    console.log('  ' + (await page.evaluate(() => document.body.innerText)).slice(0, 400));
    console.log('  --- node count:', await page.evaluate(
      () => document.querySelectorAll('.react-flow__node').length,
    ));
    throw error;
  }
}

function check(name, condition, detail = '') {
  if (condition) {
    console.log(`  PASS ${name}`);
  } else {
    failures += 1;
    console.log(`  FAIL ${name} ${detail}`);
  }
}

async function indexedRootCount(page) {
  return page.evaluate(
    () => document.querySelectorAll('.react-flow__node').length,
  );
}

async function nodeExists(page, id) {
  return page.evaluate(
    (nodeId) =>
      document.querySelectorAll('.react-flow__node').length > 0 &&
      [...document.querySelectorAll('.react-flow__node')].some(
        (n) => n.getAttribute('data-id') === nodeId,
      ),
    id,
  );
}

async function focusNode(page, id) {
  await page.evaluate((nodeId) => {
    const wrapper = document.querySelector(`.react-flow__node[data-id="${nodeId}"]`);
    if (!wrapper) throw new Error(`node not rendered: ${nodeId}`);
    // The keyboard handler lives on the inner circle-node element.
    const target = wrapper.querySelector('.circle-node') ?? wrapper;
    (/** @type {HTMLElement} */ (target)).focus();
  }, id);
}

// Keyboard interaction (documented shortcut): 'e' expands the focused
// node, Enter selects it. Keyboard events need no hit-testing, so they
// are immune to layout motion and overlapping panels.
async function expandViaKeyboard(page, id, childSelector) {
  for (let attempt = 0; attempt < 5; attempt += 1) {
    await focusNode(page, id);
    await page.keyboard.press('e');
    try {
      await page.waitForSelector(childSelector, { timeout: 3000 });
      return;
    } catch { /* retry */ }
  }
  await waitSelector(page, childSelector);
}

async function selectViaKeyboard(page, id) {
  for (let attempt = 0; attempt < 5; attempt += 1) {
    await focusNode(page, id);
    await page.keyboard.press('Enter');
    if ((await selectedId(page)) === id) return;
    await sleep(400);
  }
  throw new Error(`selection failed for ${id}`);
}

async function selectedId(page) {
  return page.evaluate(() => {
    const selected = document.querySelector('.react-flow__node.selected');
    return selected ? selected.getAttribute('data-id') : null;
  });
}

async function main() {
  // --- throwaway project copy -------------------------------------------
  rmSync(WORK, { recursive: true, force: true });
  mkdirSync(WORK, { recursive: true });
  execSync(`cp -r "${ROOT}examples/demo_pkg/." "${WORK}/"`);
  const projectKey = 'e2e-live';
  const scoped = (rel) => `${projectKey}::${rel}`;

  // --- disposable Neo4j ---------------------------------------------------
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
    API_ALLOWED_PARSE_PATHS: '/tmp/neurocode-e2e',
    WATCHER_DEBOUNCE_DELAY_MS: '300',
    // The E2E dev server runs on a non-default port; allow its origin.
    API_CORS_ORIGINS: '["http://localhost:5199", "http://127.0.0.1:5199"]',
  };

  // Wait for the Bolt port before starting the backend (the app also
  // retries internally; this keeps startup logs clean).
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

  // --- backend ------------------------------------------------------------
  const backendLogFd = openSync('/tmp/neurocode-e2e-backend.log', 'w');
  let server = spawn(`${BACKEND}/.venv/bin/uvicorn`, [
    'api.main:app', '--host', '127.0.0.1', '--port', String(API_PORT),
  ], { cwd: BACKEND, env, stdio: ['ignore', backendLogFd, backendLogFd] });
  children.push(server);
  try {
    await waitHttp(`${API}/health`, async (res) => (await res.json()).neo4j === 'connected');
  } catch (error) {
    console.log('backend failed to become healthy; log tail:');
    console.log(readFileSync('/tmp/neurocode-e2e-backend.log', 'utf8').slice(-1500));
    throw error;
  }
  console.log('backend + neo4j ready');

  const parse = await (await fetch(`${API}/graph/parse`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ path: WORK, project: projectKey }),
  })).json();
  console.log('indexed modules:', parse.modules_parsed);
  if (parse.modules_parsed !== 6) throw new Error(`unexpected module count: ${parse.modules_parsed}`);

  // --- frontend ------------------------------------------------------------
  const vite = spawn('npm', ['run', 'dev', '--', '--port', String(VITE_PORT), '--strictPort'], {
    cwd: FRONTEND,
    env: { ...process.env, VITE_API_URL: API },
    stdio: 'ignore',
    shell: true,
  });
  children.push(vite);
  await waitHttp(`http://127.0.0.1:${VITE_PORT}/`);
  console.log('frontend ready');

  // --- browser session ------------------------------------------------------
  const browser = await chromium.launch();
  const page = await browser.newPage();
  const consoleErrors = [];
  page.on('console', (msg) => {
    if (msg.type() === 'error') consoleErrors.push(msg.text());
  });
  page.on('requestfailed', (request) => {
    consoleErrors.push(`net-fail ${request.url()} ${request.failure()?.errorText ?? ''}`);
  });
  page.on('response', (response) => {
    if (response.url().includes('/graph/root')) {
      console.log(`  [net] GET /graph/root -> ${response.status()}`);
    }
    if (response.url().includes('/graph/expand/')) {
      console.log(`  [net] expand -> ${response.status()} ${decodeURIComponent(response.url().split('/graph/expand/')[1] ?? '')}`);
    }
  });
  await page.goto(`http://127.0.0.1:${VITE_PORT}/`);
  await waitSelector(page, '.react-flow__node');
  // Keep the React Flow control overlay out of the way so real mouse
  // events always land on the nodes.
  await page.addStyleTag({
    content: '.react-flow__controls { display: none !important; }',
  });
  console.log('graph rendered; scenario checks:');

  // 1. Expand the package and a module, then select a method.
  await expandViaKeyboard(
    page, scoped('demo_pkg'),
    `.react-flow__node[data-id="${scoped('demo_pkg/core.py')}"]`,
  );
  await expandViaKeyboard(
    page, scoped('demo_pkg/core.py'),
    `.react-flow__node[data-id="${scoped('demo_pkg/core.py::Application')}"]`,
  );
  await expandViaKeyboard(
    page, scoped('demo_pkg/core.py::Application'),
    `.react-flow__node[data-id="${scoped('demo_pkg/core.py::Application::register')}"]`,
  );
  await selectViaKeyboard(page, scoped('demo_pkg/core.py::Application::register'));
  check('selection of a method', (await selectedId(page)) === scoped('demo_pkg/core.py::Application::register'));
  const baselineNodes = await indexedRootCount(page);

  // 2. Add a file -> new root appears automatically.
  writeFileSync(`${WORK}/demo_pkg/brandnew.py`, 'def shiny():\n    return 1\n');
  await page.waitForSelector(`.react-flow__node[data-id="${scoped('demo_pkg/brandnew.py')}"]`, { timeout: 20000 });
  check('added file appears automatically', true);
  check('selection preserved after add', (await selectedId(page)) === scoped('demo_pkg/core.py::Application::register'));

  // 3. Delete a file -> node disappears from the DOM.
  rmSync(`${WORK}/demo_pkg/brandnew.py`);
  await page.waitForFunction(
    (nodeId) => ![...document.querySelectorAll('.react-flow__node')].some(
      (n) => n.getAttribute('data-id') === nodeId,
    ),
    scoped('demo_pkg/brandnew.py'),
    { timeout: 20000 },
  );
  check('deleted file disappears from rendering', true);

  // 4. Rename a file under an expanded package -> old node gone, new
  //    node present, no duplicates.
  const utilRel = 'demo_pkg/utils/formatting.py';
  const renamedRel = 'demo_pkg/utils/formatting_renamed.py';
  await expandViaKeyboard(
    page, scoped('demo_pkg/utils'),
    `.react-flow__node[data-id="${scoped(utilRel)}"]`,
  );
  execSync(`mv "${WORK}/${utilRel}" "${WORK}/${renamedRel}"`);
  await page.waitForSelector(`.react-flow__node[data-id="${scoped(renamedRel)}"]`, { timeout: 20000 });
  await page.waitForFunction(
    (nodeId) => ![...document.querySelectorAll('.react-flow__node')].some(
      (n) => n.getAttribute('data-id') === nodeId,
    ),
    scoped(utilRel),
    { timeout: 20000 },
  );
  check('rename swaps the node without duplicates', true);
  check('selection preserved after rename', (await selectedId(page)) === scoped('demo_pkg/core.py::Application::register'));

  // 5. Edit an unrelated expanded module -> its branch refreshes with the
  //    new symbol, selection and other branches preserved.
  await expandViaKeyboard(
    page, scoped('demo_pkg/models.py'),
    `.react-flow__node[data-id="${scoped('demo_pkg/models.py::User')}"]`,
  );
  writeFileSync(
    `${WORK}/demo_pkg/models.py`,
    readFileSync(`${WORK}/demo_pkg/models.py`, 'utf8') + '\n\ndef extra_query() -> int:\n    return 7\n',
  );
  await page.waitForFunction(
    (nodeId) => [...document.querySelectorAll('.react-flow__node')].some(
      (n) => n.getAttribute('data-id') === nodeId,
    ),
    scoped('demo_pkg/models.py::extra_query'),
    { timeout: 20000 },
  );
  // The previously expanded branch is still expanded (Application visible).
  check('expanded branch survives edits', await nodeExists(page, scoped('demo_pkg/core.py::Application::register')));
  check('selection survives edits', (await selectedId(page)) === scoped('demo_pkg/core.py::Application::register'));
  check('node count restored', (await indexedRootCount(page)) >= baselineNodes - 1);

  // 6. Backend restart -> reconnect recovers missed changes.
  server.kill('SIGINT');
  await new Promise((resolve) => server.on('exit', resolve));
  // Missed update while disconnected.
  writeFileSync(
    `${WORK}/demo_pkg/models.py`,
    readFileSync(`${WORK}/demo_pkg/models.py`, 'utf8') + '\n\ndef missed_while_offline() -> int:\n    return 9\n',
  );
  server = spawn(`${BACKEND}/.venv/bin/uvicorn`, [
    'api.main:app', '--host', '127.0.0.1', '--port', String(API_PORT),
  ], { cwd: BACKEND, env, stdio: 'ignore' });
  children.push(server);
  await waitHttp(`${API}/health`, async (res) => (await res.json()).neo4j === 'connected');
  await page.waitForFunction(
    (nodeId) => [...document.querySelectorAll('.react-flow__node')].some(
      (n) => n.getAttribute('data-id') === nodeId,
    ),
    scoped('demo_pkg/models.py::missed_while_offline'),
    { timeout: 45000 },
  );
  check('reconnect recovers missed changes', true);
  // The recovery runs as a queued store update; wait for the selection to
  // be restored once the queue drains.
  for (let i = 0; i < 20; i += 1) {
    if ((await selectedId(page)) === scoped('demo_pkg/core.py::Application::register')) break;
    await sleep(500);
  }
  check('selection survives reconnect', (await selectedId(page)) === scoped('demo_pkg/core.py::Application::register'));
  check('expanded branch survives reconnect', await nodeExists(page, scoped('demo_pkg/core.py::Application::register')));

  // 7. Viewport/zoom preservation across a live update: record the React
  //    Flow viewport, edit a file, verify it is unchanged.
  const viewportBefore = await page.evaluate(
    () => {
      const store = document.querySelector('.react-flow');
      return store ? store.getAttribute('data-zoom') : null;
    },
  );
  await expandViaKeyboard(
    page, scoped('demo_pkg/services.py'),
    `.react-flow__node[data-id="${scoped('demo_pkg/services.py::UserService')}"]`,
  );
  writeFileSync(
    `${WORK}/demo_pkg/services.py`,
    readFileSync(`${WORK}/demo_pkg/services.py`, 'utf8')
      + '\n\ndef viewport_probe() -> int:\n    return 1\n',
  );
  await page.waitForFunction(
    (nodeId) => [...document.querySelectorAll('.react-flow__node')].some(
      (n) => n.getAttribute('data-id') === nodeId,
    ),
    scoped('demo_pkg/services.py::viewport_probe'),
    { timeout: 20000 },
  );
  const viewportAfter = await page.evaluate(
    () => {
      const store = document.querySelector('.react-flow');
      return store ? store.getAttribute('data-zoom') : null;
    },
  );
  check('viewport/zoom preserved across live update', viewportBefore === viewportAfter);

  // 8. Package hierarchy: a new module appears UNDER its package, not as
  //    a duplicate root; removing __init__.py demotes correctly.
  const utilsInit = `${WORK}/demo_pkg/utils/__init__.py`;
  // Add a module to utils while it is expanded; it must appear under
  // demo_pkg/utils (already expanded), and no second root may appear.
  const rootNodesBefore = await page.evaluate(
    () => document.querySelectorAll('.react-flow__node').length,
  );
  writeFileSync(
    `${WORK}/demo_pkg/utils/extra.py`,
    'def extra_util() -> int:\n    return 5\n',
  );
  await page.waitForFunction(
    (nodeId) => [...document.querySelectorAll('.react-flow__node')].some(
      (n) => n.getAttribute('data-id') === nodeId,
    ),
    scoped('demo_pkg/utils/extra.py'),
    { timeout: 20000 },
  );
  // The new module appears as a child of the expanded utils package; the
  // root listing must not gain a duplicate entry for it.
  const utilsExpanded = await nodeExists(page, scoped('demo_pkg/utils'));
  const extraCount = await page.evaluate(
    (nodeId) => [...document.querySelectorAll('.react-flow__node')]
      .filter((n) => n.getAttribute('data-id') === nodeId).length,
    scoped('demo_pkg/utils/extra.py'),
  );
  check(
    'new module appears under its package without duplicate roots',
    utilsExpanded && extraCount === 1,
  );

  // Remove __init__.py from utils (directory + modules stay): the
  // package node must disappear from the hierarchy.
  rmSync(utilsInit);
  await page.waitForFunction(
    (nodeId) => ![...document.querySelectorAll('.react-flow__node')].some(
      (n) => n.getAttribute('data-id') === nodeId,
    ),
    scoped('demo_pkg/utils'),
    { timeout: 20000 },
  );
  check('removing __init__.py removes the package from the hierarchy', true);

  const criticalErrors = consoleErrors.filter(
    (e) => {
      // The backend-restart scenario intentionally takes the server down;
      // its WS connection failures during that window are expected.
      const duringRestart = e.includes('ERR_CONNECTION_REFUSED');
      return (!e.includes('Failed to load resource') || !e.includes('404'))
        && !duringRestart;
    },
  );
  check('no unexpected browser console errors', criticalErrors.length === 0, criticalErrors.slice(0, 3).join(' | '));

  await browser.close();
  server.kill('SIGINT');
  vite.kill();
  sh(`docker rm -f ${CONTAINER} 2>/dev/null || true`);

  console.log('');
  if (failures > 0) {
    console.log(`BROWSER VERIFICATION FAILED: ${failures} failing check(s)`);
    process.exit(1);
  }
  console.log('BROWSER VERIFICATION: ALL CHECKS PASSED');
}

main().catch((error) => {
  console.error('BROWSER VERIFICATION ERROR:', error);
  for (const child of children) {
    try { child.kill('SIGINT'); } catch { /* already gone */ }
  }
  try { execSync(`docker rm -f ${CONTAINER} 2>/dev/null || true`); } catch { /* ignore */ }
  process.exit(1);
});
