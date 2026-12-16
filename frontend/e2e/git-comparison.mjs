/**
 * Phase 7 Git Comparison browser automation.
 *
 * Boots disposable Dockerized Neo4j + uvicorn + Vite dev server against a
 * temporary multi-branch Git repository and drives Chromium through:
 *  1. Comparing divergent branches in both `branches` and `merge_base` modes
 *  2. Inspecting a deleted function (`legacy_helper`) and its former caller on Base
 *  3. Switching sides (`Base` -> `Target`) on a modified function (`run`)
 *  4. Inspecting a renamed/moved file (`app/movable.py` -> `app/relocated.py`)
 *  5. Comparing a dirty working tree, editing again, and proving stale
 *     working-tree excerpts are rejected rather than displayed as current
 *  6. Keyboard navigation, preserved explorer state, untouched Git repo state,
 *     and zero unexpected browser console errors.
 */

import { chromium } from 'playwright';
import { execFileSync, execSync, spawn } from 'node:child_process';
import { mkdirSync, openSync, rmSync, unlinkSync, writeFileSync } from 'node:fs';
import { setTimeout as sleep } from 'node:timers/promises';

const ROOT = new URL('../..', import.meta.url).pathname;
const BACKEND = `${ROOT}backend`;
const FRONTEND = `${ROOT}frontend`;
const WORK = '/tmp/neurocode-e2e-git/repo';
const API_PORT = 48390;
const VITE_PORT = 5399;
const NEO4J_PORT = 48391;
const CONTAINER = 'neurocode-e2e-git';
const API = `http://127.0.0.1:${API_PORT}`;

const children = [];
let failures = 0;

function sh(cmd) {
  execSync(cmd, { stdio: ['ignore', 'ignore', 'pipe'] });
}

function git(repo, args, envExtra = {}) {
  return execFileSync('git', ['-C', repo, ...args], {
    env: { ...process.env, GIT_TERMINAL_PROMPT: '0', ...envExtra },
    encoding: 'utf8',
  }).trim();
}

function writeRepoFiles(repo, files) {
  for (const [rel, content] of Object.entries(files)) {
    const full = `${repo}/${rel}`;
    mkdirSync(full.slice(0, full.lastIndexOf('/')), { recursive: true });
    writeFileSync(full, content, 'utf8');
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

async function focusCanvasNode(page, id) {
  await page.evaluate((nodeId) => {
    const wrapper = document.querySelector(`.react-flow__node[data-id="${nodeId}"]`);
    if (!wrapper) throw new Error(`node not rendered: ${nodeId}`);
    const target = wrapper.querySelector('.circle-node') ?? wrapper;
    target.focus();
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

async function waitHttp(url, pred, timeoutMs = 120000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const res = await fetch(url);
      if (res.ok && (pred === undefined || (await pred(res)))) return;
    } catch { /* retry */ }
    await sleep(500);
  }
  throw new Error(`timeout waiting for ${url}`);
}

function buildTempRepo() {
  rmSync(WORK, { recursive: true, force: true });
  mkdirSync(WORK, { recursive: true });
  git(WORK, ['init', '-b', 'main']);
  git(WORK, ['config', 'user.name', 'NeuroCode E2E']);
  git(WORK, ['config', 'user.email', 'e2e@neurocode.local']);
  git(WORK, ['config', 'commit.gpgsign', 'false']);

  writeRepoFiles(WORK, {
    '.gitignore': 'ignored_*.py\n',
    'app/__init__.py': '"""App."""\n',
    'core/__init__.py': '"""Core."""\n',
    'tests/__init__.py': '"""Tests."""\n',
    'core/legacy.py': (
      'def legacy_helper(x: int) -> int:\n    return x + 1\n\n\n' +
      'def target_a() -> str:\n    return "a"\n'
    ),
    'app/repository.py': (
      'from core.legacy import target_a\n\n\n' +
      'def fetch(item_id: int) -> str:\n    return target_a()\n'
    ),
    'app/service.py': (
      'from app.repository import fetch\n\n\n' +
      'def run(item_id: int) -> str:\n    return fetch(item_id)\n'
    ),
    'app/legacy_client.py': (
      'from core.legacy import legacy_helper\n\n\n' +
      'def call_legacy(x: int) -> int:\n    return legacy_helper(x)\n'
    ),
    'app/movable.py': 'def keep_me() -> str:\n    return "unchanged"\n',
    'app/consumer.py': (
      'from app.movable import keep_me\n\n\n' +
      'def consume() -> str:\n    return keep_me()\n'
    ),
    'tests/test_flow.py': (
      'from app.legacy_client import call_legacy\n\n\n' +
      'def test_legacy_flow() -> None:\n    assert call_legacy(1) == 2\n'
    ),
  });
  git(WORK, ['add', '-A']);
  git(WORK, ['commit', '-m', 'Base B'], {
    GIT_AUTHOR_DATE: '2026-01-01T00:00:01+00:00',
    GIT_COMMITTER_DATE: '2026-01-01T00:00:01+00:00',
  });

  git(WORK, ['checkout', '-b', 'feature/change-impact']);
  unlinkSync(`${WORK}/app/movable.py`);
  writeRepoFiles(WORK, {
    'core/legacy.py': (
      'def new_helper(x: int) -> int:\n    return x + 2\n\n\n' +
      'def target_a() -> str:\n    return "a"\n'
    ),
    'app/service.py': (
      'from app.repository import fetch\n\n\n' +
      'def run(item_id: int) -> str:\n    return fetch(item_id + 1)\n'
    ),
    'app/relocated.py': 'def keep_me() -> str:\n    return "unchanged"\n',
    'app/consumer.py': (
      'from app.relocated import keep_me\n\n\n' +
      'def consume() -> str:\n    return keep_me()\n'
    ),
  });
  git(WORK, ['add', '-A']);
  git(WORK, ['commit', '-m', 'Feature changes'], {
    GIT_AUTHOR_DATE: '2026-01-01T00:00:02+00:00',
    GIT_COMMITTER_DATE: '2026-01-01T00:00:02+00:00',
  });

  git(WORK, ['checkout', 'main']);
  writeRepoFiles(WORK, {
    'core/main_only.py': 'def main_only_feature() -> str:\n    return "main"\n',
  });
  git(WORK, ['add', '-A']);
  git(WORK, ['commit', '-m', 'Main M1'], {
    GIT_AUTHOR_DATE: '2026-01-01T00:00:03+00:00',
    GIT_COMMITTER_DATE: '2026-01-01T00:00:03+00:00',
  });

  git(WORK, ['checkout', '--orphan', 'scale-check']);
  git(WORK, ['rm', '-rf', '.']);
  const scaleCallers = Array.from({ length: 125 }, (_, j) => {
    const idx = String(j).padStart(3, '0');
    return `def scale_test_${idx}():\n    return scale_core()\n`;
  }).join('');
  writeRepoFiles(WORK, {
    'test_scale.py': `def scale_core():\n    return 1\n${scaleCallers}`,
    'unres_case.py': 'def dead_ref_holder():\n    return missing_unknown_sym()\n',
  });
  git(WORK, ['add', '-A']);
  git(WORK, ['commit', '-m', 'Scale & Unresolved Base'], {
    GIT_AUTHOR_DATE: '2026-01-01T00:00:04+00:00',
    GIT_COMMITTER_DATE: '2026-01-01T00:00:04+00:00',
  });
  const scaleBaseSha = git(WORK, ['rev-parse', 'HEAD']);

  writeRepoFiles(WORK, {
    'test_scale.py': `def scale_core():\n    return 2\n${scaleCallers}`,
    'unres_case.py': 'def dead_ref_holder():\n    return 0\n',
  });
  git(WORK, ['add', '-A']);
  git(WORK, ['commit', '-m', 'Scale & Unresolved Target'], {
    GIT_AUTHOR_DATE: '2026-01-01T00:00:05+00:00',
    GIT_COMMITTER_DATE: '2026-01-01T00:00:05+00:00',
  });
  const scaleTargetSha = git(WORK, ['rev-parse', 'HEAD']);

  git(WORK, ['checkout', 'feature/change-impact']);
  return { scaleBaseSha, scaleTargetSha };
}

async function main() {
  const { scaleBaseSha, scaleTargetSha } = buildTempRepo();
  const projectKey = 'e2e-git';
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
    API_ALLOWED_PARSE_PATHS: '/tmp/neurocode-e2e-git',
    WATCHER_ENABLED: 'false',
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
    await sleep(1000);
  }

  const backendLogFd = openSync('/tmp/neurocode-e2e-git-backend.log', 'w');
  const server = spawn(`${BACKEND}/.venv/bin/uvicorn`, [
    'api.main:app', '--host', '127.0.0.1', '--port', String(API_PORT),
  ], { cwd: BACKEND, env, stdio: ['ignore', backendLogFd, backendLogFd] });
  children.push(server);

  await waitHttp(`${API}/health`, async (res) => (await res.json()).neo4j === 'connected');

  const parse = await (await fetch(`${API}/graph/parse`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ path: WORK, project: projectKey }),
  })).json();
  if (parse.status !== 'completed') {
    throw new Error(`parse failed: ${JSON.stringify(parse)}`);
  }

  const vite = spawn('npx', ['vite', '--host', '127.0.0.1', '--port', String(VITE_PORT), '--strictPort'], {
    cwd: FRONTEND,
    env: {
      ...process.env,
      VITE_API_URL: API,
      VITE_WS_URL: `ws://127.0.0.1:${API_PORT}/ws`,
    },
    stdio: 'ignore',
  });
  children.push(vite);
  await waitHttp(`http://127.0.0.1:${VITE_PORT}`);

  const headBefore = git(WORK, ['rev-parse', 'HEAD']);
  const refsBefore = git(WORK, ['show-ref']);

  const browser = await chromium.launch({ headless: true });
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  const consoleErrors = [];
  page.on('pageerror', (err) => consoleErrors.push(String(err)));
  page.on('console', (msg) => {
    if (msg.type() === 'error') consoleErrors.push(msg.text());
  });

  await page.goto(`http://127.0.0.1:${VITE_PORT}`);
  await page.waitForSelector(`.react-flow__node[data-id="${scoped('app')}"]`, { timeout: 30000 });

  // Expand `app` and select `app` to establish explorer state to preserve.
  await selectViaKeyboard(page, scoped('app'));
  await expandViaKeyboard(
    page,
    scoped('app'),
    `.react-flow__node[data-id="${scoped('app/service.py')}"]`,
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

  const viewportBefore = await settledViewport();

  // Open Git Comparison via keyboard focus + Enter on Compare Git button.
  const toggleBtn = page.getByRole('button', { name: 'Compare Git' });
  await toggleBtn.focus();
  await page.keyboard.press('Enter');
  await page.waitForSelector('[data-testid="git-compare-panel"]', { timeout: 10000 });
  check('Git Comparison panel opens via keyboard', true);

  // 1. Direct branches comparison: main -> feature/change-impact (shows main_only_feature).
  await page.waitForSelector('select#git-base-input', { timeout: 10000 });
  await page.selectOption('#git-mode-select', 'branches');
  await page.selectOption('#git-base-input', 'main');
  await page.selectOption('#git-target-input', 'feature/change-impact');
  await page.getByTestId('git-compare-panel').getByRole('button', { name: 'Compare', exact: true }).click();
  await page.waitForSelector('.git-direction-card', { timeout: 20000 });
  const branchesText = await page.locator('[data-testid="git-compare-panel"]').innerText();
  check('branches mode shows main-only symbol', branchesText.includes('main_only_feature'));

  // 2. Merge-base comparison: main -> feature/change-impact (main_only_feature disappears!).
  await page.selectOption('#git-mode-select', 'merge_base');
  await page.getByTestId('git-compare-panel').getByRole('button', { name: 'Compare', exact: true }).click();
  await page.waitForFunction(
    () => {
      const panel = document.querySelector('[data-testid="git-compare-panel"]');
      return panel?.textContent?.includes('Mode: merge_base') && !panel?.textContent?.includes('main_only_feature');
    },
    null,
    { timeout: 20000 },
  );
  const mbText = await page.locator('[data-testid="git-compare-panel"]').innerText();
  check('merge-base omits main-only symbol', !mbText.includes('main_only_feature'));
  check('moved file displays before -> after path', mbText.includes('app/movable.py') && mbText.includes('app/relocated.py'));

  // 3. Inspect deleted function `legacy_helper` on Base + verify former caller `call_legacy` in impact.
  const legacyRow = page.locator('.git-change-item', { hasText: 'legacy_helper' }).first();
  await legacyRow.getByRole('button', { name: 'View Base' }).click();
  await page.waitForSelector('.source-panel .source-code', { timeout: 10000 });
  const baseLegacySrc = await page.locator('.source-panel .source-code').innerText();
  check('deleted symbol opens base blob', baseLegacySrc.includes('def legacy_helper') && baseLegacySrc.includes('return x + 1'));
  check('base impact lists former caller call_legacy', mbText.includes('app/legacy_client.py::call_legacy'));

  // Close SourcePanel with Escape key.
  await page.keyboard.press('Escape');
  await page.waitForFunction(() => !document.querySelector('.source-panel'), null, { timeout: 5000 });
  check('Escape closes Comparison Source panel', true);

  // 4. Switch sides on modified `app/service.py::run` (Base -> Target).
  const runRow = page.locator('.git-change-item', { hasText: 'app/service.py:4' }).first();
  await runRow.getByRole('button', { name: 'View Base' }).click();
  await page.waitForSelector('.source-panel .source-code', { timeout: 10000 });
  const runBase = await page.locator('.source-panel .source-code').innerText();
  check('modified symbol Base shows return fetch(item_id)', runBase.includes('return fetch(item_id)'));

  await page.locator('.source-panel').getByRole('button', { name: 'Target' }).click();
  await page.waitForFunction(
    () => document.querySelector('.source-panel .source-code')?.textContent?.includes('item_id + 1'),
    null,
    { timeout: 10000 },
  );
  check('switching to Target shows return fetch(item_id + 1)', true);
  await page.keyboard.press('Escape');

  // 5. Dirty working tree: stage edit, make another unstaged edit, add untracked file -> compare -> edit again -> stale rejected!
  writeRepoFiles(WORK, {
    'app/service.py': 'from app.repository import fetch\n\n\ndef run(item_id: int) -> str:\n    return fetch(item_id + 10)\n',
  });
  git(WORK, ['add', 'app/service.py']);
  writeRepoFiles(WORK, {
    'app/service.py': 'from app.repository import fetch\n\n\ndef run(item_id: int) -> str:\n    return fetch(item_id + 20)\n',
    'app/untracked_mod.py': 'def scratch() -> str:\n    return "untracked"\n',
  });

  await page.selectOption('#git-mode-select', 'working_tree');
  await page.fill('#git-base-input', 'HEAD');
  await page.getByTestId('git-compare-panel').getByRole('button', { name: 'Compare', exact: true }).click();
  await page.waitForFunction(
    () => document.querySelector('[data-testid="git-compare-panel"]')?.textContent?.includes('Mode: working_tree'),
    null,
    { timeout: 20000 },
  );
  const wtPanelText = await page.locator('[data-testid="git-compare-panel"]').innerText();
  check('working tree includes untracked file', wtPanelText.includes('untracked_mod.py'));

  const wtRunRow = page.locator('.git-change-item', { hasText: 'app/service.py:4' }).first();
  await wtRunRow.getByRole('button', { name: 'View Target' }).click();
  await page.waitForFunction(
    () => document.querySelector('.source-panel .source-code')?.textContent?.includes('item_id + 20'),
    null,
    { timeout: 10000 },
  );
  check('dirty working tree serves actual disk content (item_id + 20)', true);

  // Edit again on disk AFTER comparison!
  writeRepoFiles(WORK, {
    'app/service.py': 'from app.repository import fetch\n\n\ndef run(item_id: int) -> str:\n    return fetch(item_id + 99)\n',
  });
  await page.locator('.source-panel').getByRole('button', { name: 'Close' }).click();
  await wtRunRow.getByRole('button', { name: 'View Target' }).click();
  await page.waitForFunction(
    () => {
      const sp = document.querySelector('.source-panel');
      return sp?.textContent?.includes('Working tree changed') && !sp?.textContent?.includes('item_id + 99');
    },
    null,
    { timeout: 10000 },
  );
  check('stale working-tree excerpt is rejected after post-compare edit', true);

  // Verify Git index still holds staged `item_id + 10` and repo HEAD/refs never changed!
  const stagedAfter = git(WORK, ['show', ':app/service.py']);
  check('Git index staged content preserved', stagedAfter.includes('item_id + 10'));
  check('Git HEAD and refs unchanged', git(WORK, ['rev-parse', 'HEAD']) === headBefore && git(WORK, ['show-ref']) === refsBefore);

  // Close SourcePanel overlay, then verify high-degree (>100) impact counts, >100 source navigation,
  // and removed-unresolved classification via commits mode in Chromium.
  await page.locator('.source-panel').getByRole('button', { name: 'Close' }).click();
  await page.selectOption('#git-mode-select', 'commits');
  await page.fill('#git-base-input', scaleBaseSha);
  await page.fill('#git-target-input', scaleTargetSha);
  await page.getByTestId('git-compare-panel').getByRole('button', { name: 'Compare', exact: true }).click();
  await page.waitForFunction(
    () => {
      const panel = document.querySelector('[data-testid="git-compare-panel"]');
      return panel?.textContent?.includes('Mode: commits') && panel?.textContent?.includes('125 / 125');
    },
    null,
    { timeout: 20000 },
  );

  const scaleText = await page.locator('[data-testid="git-compare-panel"]').innerText();
  const unresolvedText = await page
    .locator('[data-testid="git-compare-panel"] [aria-label="Unresolved reference changes"]')
    .innerText();
  check('high-degree Git UI displays full 125 impact and test totals', scaleText.includes('125 / 125'));
  check('high-degree Git UI displays Incoming dependents (1–100 of 125)', scaleText.includes('1–100 of 125'));
  check('removed unresolved reference is labeled Removed unresolved', unresolvedText.includes('Removed unresolved') && unresolvedText.includes('missing_unknown_sym'));
  check('deleted unresolved reference is never labeled Newly resolved', !unresolvedText.includes('Newly resolved'));

  // Page to evidence items 101-125 and open source for caller beyond position 100.
  await page.getByTestId('git-compare-panel').getByRole('button', { name: 'Next impact evidence' }).click();
  await page.waitForFunction(
    () => document.querySelector('[data-testid="git-compare-panel"]')?.textContent?.includes('scale_test_124'),
    null,
    { timeout: 15000 },
  );
  const caller124Link = page.locator('[data-testid="git-compare-panel"] button', { hasText: 'scale_test_124' }).first();
  await caller124Link.click();
  await page.waitForSelector('.source-panel .source-code', { timeout: 10000 });
  const caller124Src = await page.locator('.source-panel .source-code').innerText();
  check('source navigation works beyond caller 100 (scale_test_124)', caller124Src.includes('def scale_test_124'));
  await page.locator('.source-panel').getByRole('button', { name: 'Close' }).click();

  // Close Git Comparison and verify explorer state + no historical deleted node injected.
  await page.getByRole('button', { name: 'Close Git comparison' }).click();
  await page.waitForSelector(`.react-flow__node[data-id="${scoped('app/service.py')}"]`, { timeout: 5000 });
  const viewportAfter = await settledViewport();
  const selectedAfter = await page.evaluate(() => {
    const el = document.querySelector('.react-flow__node.selected');
    return el ? el.getAttribute('data-id') : null;
  });
  const hasLegacyInGraph = await page.evaluate(
    (id) => Boolean(document.querySelector(`.react-flow__node[data-id="${id}"]`)),
    scoped('core/legacy.py::legacy_helper'),
  );
  check('explorer selection preserved', selectedAfter === scoped('app'));
  check('explorer viewport preserved', viewportAfter === viewportBefore);
  check('deleted historical symbol never inserted into live explorer', !hasLegacyInGraph);

  const unexpectedErrors = consoleErrors.filter(
    (err) => !err.includes('status of 409'),
  );
  check('no unexpected browser console errors', unexpectedErrors.length === 0, unexpectedErrors.join(' | '));

  await browser.close();
  server.kill('SIGINT');
  vite.kill();
  sh(`docker rm -f ${CONTAINER} 2>/dev/null || true`);

  console.log('');
  if (failures > 0) {
    console.log(`GIT COMPARISON E2E FAILED: ${failures} failing check(s)`);
    process.exit(1);
  }
  console.log('GIT COMPARISON E2E: ALL CHECKS PASSED');
}

main().catch((error) => {
  console.error('GIT COMPARISON E2E ERROR:', error);
  for (const child of children) {
    try { child.kill('SIGINT'); } catch { /* ignore */ }
  }
  try { execSync(`docker rm -f ${CONTAINER} 2>/dev/null || true`); } catch { /* ignore */ }
  process.exit(1);
});
