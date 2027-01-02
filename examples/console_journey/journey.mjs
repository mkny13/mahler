#!/usr/bin/env node
// Integrated #1119 console journey (mahler#1257): drives headless Chrome over the
// DevTools protocol. Built-ins only (global WebSocket, fetch, node:sqlite): no
// Playwright, no npm packages.
//
//   node journey.mjs <console-url> --home <MAHLER_HOME of the fixture> --out <png dir>
//                    [--chrome <path>] [--project groundwork] [--other mahler]
//
// Exits 0 only if every step passes at desktop (1280x900) and phone (390x844).
// A failed assertion prints `STEP FAIL <layout>: <step>: <reason>` and exits 1.

import { spawn } from 'node:child_process';
import { mkdtempSync, mkdirSync, readFileSync, writeFileSync, existsSync, rmSync } from 'node:fs';
import { DatabaseSync } from 'node:sqlite';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const argv = process.argv.slice(2);
const opt = (name, dflt) => { const i = argv.indexOf(`--${name}`); return i >= 0 ? argv[i + 1] : dflt; };
const baseUrl = argv.find((a, i) => !a.startsWith('--') && !(i > 0 && argv[i - 1].startsWith('--')));
const home = opt('home');
const outDir = opt('out', 'screenshots');
const defaultChrome = process.platform === 'darwin'
  ? '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
  : 'google-chrome';
const chromePath = opt('chrome', process.env.MAHLER_CONSOLE_CHROME || defaultChrome);
const PROJECT = opt('project', 'groundwork');
const OTHER = opt('other', 'mahler');
if (!baseUrl || !home) { console.error('usage: journey.mjs <url> --home <dir> [--out dir]'); process.exit(2); }
if (!existsSync(chromePath)) { console.error(`Chrome not found at ${chromePath}`); process.exit(3); }
mkdirSync(outDir, { recursive: true });

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// ---- minimal CDP client ----
class Cdp {
  constructor(ws) { this.ws = ws; this.id = 0; this.pending = new Map(); this.handlers = []; }
  static async open(url) {
    const ws = new WebSocket(url);
    await new Promise((res, rej) => { ws.onopen = res; ws.onerror = () => rej(new Error('ws error')); });
    const c = new Cdp(ws);
    ws.onmessage = (m) => {
      const msg = JSON.parse(m.data);
      if (msg.id && c.pending.has(msg.id)) {
        const { res, rej } = c.pending.get(msg.id); c.pending.delete(msg.id);
        msg.error ? rej(new Error(msg.error.message)) : res(msg.result);
      } else if (msg.method) { c.handlers.forEach((h) => h(msg)); }
    };
    return c;
  }
  send(method, params = {}, sessionId) {
    const id = ++this.id;
    this.ws.send(JSON.stringify({ id, method, params, sessionId }));
    return new Promise((res, rej) => this.pending.set(id, { res, rej }));
  }
}

async function launchChrome() {
  const profile = mkdtempSync(join(tmpdir(), 'journey-chrome-'));
  const proc = spawn(chromePath, ['--headless=new', '--remote-debugging-port=0', `--user-data-dir=${profile}`,
    '--no-first-run', '--no-default-browser-check', '--disable-extensions', 'about:blank'], { stdio: 'ignore' });
  const portFile = join(profile, 'DevToolsActivePort');
  for (let i = 0; i < 100 && !existsSync(portFile); i++) await sleep(100);
  if (!existsSync(portFile)) { proc.kill(); throw new Error('Chrome did not publish a DevTools port'); }
  const [port, path] = readFileSync(portFile, 'utf8').trim().split('\n');
  return { proc, profile, wsUrl: `ws://127.0.0.1:${port}${path}` };
}

// ---- ledger / config readers (the fixture's, never ~/.mahler) ----
const dbRows = (sql, ...args) => {
  const db = new DatabaseSync(join(home, 'mahler.db'), { readOnly: true });
  try { return db.prepare(sql).all(...args); } finally { db.close(); }
};
const eventKinds = () => dbRows("SELECT kind FROM events WHERE kind LIKE 'priority_boost_%' OR kind LIKE 'project_%' ORDER BY id").map((r) => r.kind);
const maxParallel = (project) => {
  const text = readFileSync(join(home, 'config.toml'), 'utf8');
  const m = text.match(new RegExp(`\\[projects\\.${project}\\][^\\[]*?max_parallel\\s*=\\s*(\\d+)`));
  return m ? Number(m[1]) : null;
};

// ---- page driver ----
class Page {
  constructor(cdp, sessionId, layout) {
    Object.assign(this, { cdp, sid: sessionId, layout, dialogs: [], shots: 0 });
    cdp.handlers.push((m) => {
      if (m.sessionId === sessionId && m.method === 'Page.javascriptDialogOpening') {
        this.dialogs.push(m.params.message);
        cdp.send('Page.handleJavaScriptDialog', { accept: this.acceptDialogs !== false }, sessionId);
      }
    });
  }
  async ev(expr) {
    const r = await this.cdp.send('Runtime.evaluate',
      { expression: expr, awaitPromise: true, returnByValue: true }, this.sid);
    if (r.exceptionDetails) throw new Error(`page error: ${r.exceptionDetails.exception?.description || r.exceptionDetails.text}`);
    return r.result.value;
  }
  async waitFor(expr, what, ms = 8000) {
    const end = Date.now() + ms;
    while (Date.now() < end) { try { if (await this.ev(expr)) return; } catch { /* page reloading */ } await sleep(100); }
    throw new Error(`timed out waiting for ${what}`);
  }
  async goto(url) {
    await this.cdp.send('Page.navigate', { url }, this.sid);
    await this.waitFor(`document.readyState === 'complete' && !!document.querySelector('[data-console-revision]')`, `page ${url}`);
  }
  // The console remembers the last section per session, so land on Overview explicitly.
  async overview(url) { await this.goto(url); await this.section('overview'); }
  // Visible text of the console app, whitespace collapsed.
  text() { return this.ev(`document.body.innerText.replace(/\\s+/g, ' ')`); }
  // Click the first visible element matching `sel` (optionally whose text contains `has`).
  async click(sel, has = '') {
    const ok = await this.ev(`(() => {
      const el = [...document.querySelectorAll(${JSON.stringify(sel)})].find(e =>
        e.getClientRects().length && !e.disabled && e.textContent.includes(${JSON.stringify(has)}));
      if (!el) return false; el.scrollIntoView({block: 'center'}); el.click(); return true; })()`);
    if (!ok) throw new Error(`no visible enabled ${sel}${has ? ` containing "${has}"` : ''}`);
  }
  count(sel) { return this.ev(`[...document.querySelectorAll(${JSON.stringify(sel)})].filter(e => e.getClientRects().length).length`); }
  async section(key) { // desktop rail or phone tab
    await this.click(this.layout === 'phone' ? `[data-tab-go="${key}"]` : `.rail-i[data-go="${key}"]`);
    await this.waitFor(`document.querySelector('#app [data-console-revision]')?.dataset.renderedSection === ${JSON.stringify(key)}`, `section ${key}`);
  }
  async scope(name) {
    await this.ev(`(() => { const s = [...document.querySelectorAll('[data-project-scope-switcher]')].find(e => e.getClientRects().length);
      s.value = ${JSON.stringify(name)}; s.dispatchEvent(new Event('change', {bubbles: true})); })()`);
    await this.waitFor(`document.querySelector('#app [data-console-revision]')?.getAttribute('data-project-scope') === ${JSON.stringify(name)}`, `scope ${name}`);
  }
  async shot(step) {
    const { data } = await this.cdp.send('Page.captureScreenshot', { format: 'png', captureBeyondViewport: false }, this.sid);
    writeFileSync(join(outDir, `${String(++this.shots).padStart(2, '0')}-${step}-${this.layout}.png`), Buffer.from(data, 'base64'));
  }
}

const assert = (cond, msg) => { if (!cond) throw new Error(msg); };
// Headings are CSS-uppercased in innerText, so compare case-insensitively.
const has = (text, ...needles) => needles.forEach((n) => assert(text.toLowerCase().includes(n.toLowerCase()), `missing "${n}"`));
const lacks = (text, ...needles) => needles.forEach((n) => assert(!text.toLowerCase().includes(n.toLowerCase()), `unexpected "${n}"`));

async function runJourney(p) {
  const L = p.layout;
  const projectUrl = `${baseUrl}?project=${PROJECT}`;
  const steps = [];
  const step = (name, fn) => steps.push([name, fn]);

  step('a1-all-projects-page-offers-switcher', async () => {
    await p.goto(baseUrl);
    await p.shot('all-projects');
    assert(await p.count('[data-project-scope-switcher]') > 0, 'no project scope switcher on the all-projects page (mahler#1274)');
  });

  step('a2-scope-persists-and-scoped-views', async () => {
    await p.goto(projectUrl); // the all-projects page has no switcher yet (a1), so enter by URL
    await p.scope(OTHER);
    assert(new URL(await p.ev('location.href')).searchParams.get('project') === OTHER, 'URL did not follow the switcher');
    await p.scope(PROJECT);
    assert(new URL(await p.ev('location.href')).searchParams.get('project') === PROJECT, 'URL did not gain ?project=');
    await p.goto(projectUrl); // reload by link
    assert(await p.ev(`document.querySelector('[data-console-revision]').getAttribute('data-project-scope')`) === PROJECT, 'scope lost on reload');
    const sel = await p.ev(`[...document.querySelectorAll('[data-project-scope-switcher]')].find(e => e.getClientRects().length).value`);
    assert(sel === PROJECT, `switcher shows "${sel}"`);
    const leaks = ['Mahler item should not leak', 'Mahler question should not leak', 'Other project question?'];
    const wanted = { needs: ['Drive scope'], backlog: ['9 open'], releases: ['2.4.1'], stats: ['groundwork'], history: ['20'] };
    for (const [key, texts] of Object.entries(wanted)) {
      await p.section(key);
      const t = await p.text();
      has(t, ...texts); lacks(t, ...leaks);
      if (key === 'needs') await p.shot('scoped-needs-you');
      if (key === 'history') await p.shot('scoped-event-stream');
    }
    await p.section('overview');
  });

  step('b-overview-content', async () => {
    await p.overview(projectUrl);
    const t = await p.text();
    // six headline measures
    if (L === 'desktop') {
      assert(await p.count('.kpis.five .kpi') === 6, 'expected six headline measures');
      has(t, 'open', 'active', 'queued · next #33', 'waiting on you', 'blocked otherwise', 'done 7d');
    } else {
      has(t, 'open', 'active', 'queued', 'on you', 'blocked', 'done 7d');
    }
    // inline owner question with answer buttons
    has(t, 'Drive scope: drive.readonly or drive.file?');
    assert(await p.count('[data-act="answer"]') > 0, 'no inline answer button');
    // active / queued / blocked
    has(t, 'Retry batch', 'Calendar shared', 'Gmail attachments', 'Drive export', 'Chat paginate');
    // shipping: six stage dots per row (desktop table); explainer on both
    if (L === 'desktop') {
      const dots = await p.ev(`[...document.querySelectorAll('.pipe tr')].filter(r => r.querySelector('td')).map(r => r.querySelectorAll('.dot').length)`);
      assert(dots.length === 6 && dots.every((n) => n === 6), `stage dots per row: ${JSON.stringify(dots)}`);
      has(t, 'test_chat', 'agy-gemini', 'quiet 1/14d', 'verified');
    } else {
      has(t, '#44', '#43', '#38');
    }
    has(t, 'How a change ships', 'Dependencies', 'Completed · last 7 days', 'Activity',
        "What's new", 'Open issues · 30 days');
    assert(/v2\.4\.1/.test(t), 'current release version missing');
    lacks(t, 'Mahler item should not leak');
    await p.ev(`document.querySelectorAll('details').forEach(d => { if (/How a change ships/.test(d.textContent)) d.open = true; })`);
    await p.shot('overview');
    await p.ev(`window.scrollTo(0, document.body.scrollHeight)`);
    await sleep(300);
    await p.shot('overview-bottom');
  });

  step('c-prioritize-replace-stop', async () => {
    await p.overview(projectUrl);
    await p.click('[data-act="priority_boost_start"]', '1 hour');
    await p.waitFor(`document.body.innerText.includes('Priority boost active for ${PROJECT}')`, 'boost banner');
    await sleep(500);
    const labels = await p.ev(`[...document.querySelectorAll('[data-project-scope-switcher] option')].map(o => o.textContent)`);
    assert(labels.some((l) => l.startsWith(`▲ ${PROJECT}`)), `no ▲ in switcher: ${JSON.stringify(labels)}`);
    has(await p.text(), 'left', 'Extend 1 hour', 'Stop');
    await p.shot('prioritize-active');
    await p.scope(OTHER);
    await p.waitFor(`document.body.innerText.includes('Replace with 1 hour')`, 'replace controls');
    p.dialogs.length = 0;
    await p.click('[data-act="priority_boost_start"]', 'Replace with 1 hour');
    await p.waitFor(`document.body.innerText.includes('Priority boost active for ${OTHER}')`, 'replacement banner');
    assert(p.dialogs.length === 1 && p.dialogs[0].includes(`Replace the active priority boost for ${PROJECT}`),
      `expected one replacement confirmation, got ${JSON.stringify(p.dialogs)}`);
    await p.shot('prioritize-replaced');
    await p.click('[data-act="priority_boost_stop"]');
    await p.waitFor(`!document.body.innerText.includes('Priority boost active for')`, 'banner gone after Stop');
    await p.shot('prioritize-stopped');
    const kinds = eventKinds();
    for (const k of ['priority_boost_started', 'priority_boost_replaced', 'priority_boost_stopped'])
      assert(kinds.includes(k), `ledger lacks ${k}: ${JSON.stringify(kinds)}`);
    await p.scope(PROJECT);
  });

  step('d-parallel-jobs-stepper', async () => {
    await p.overview(projectUrl);
    const before = maxParallel(PROJECT), otherBefore = maxParallel(OTHER);
    assert(before === 2 && otherBefore === 1, `fixture max_parallel ${before}/${otherBefore}`);
    await p.click('[aria-label="More parallel jobs"]');
    await p.waitFor(`[...document.querySelectorAll('[aria-label="Fewer parallel jobs"]')].some(e => e.getClientRects().length && e.dataset.value === '2' && !e.disabled)`, 'stepper re-render at 3');
    assert(maxParallel(PROJECT) === 3, `max_parallel after + is ${maxParallel(PROJECT)}`);
    await p.shot('parallel-plus');
    await p.click('[aria-label="Fewer parallel jobs"]');
    await p.waitFor(`[...document.querySelectorAll('[aria-label="More parallel jobs"]')].some(e => e.getClientRects().length && e.dataset.value === '3')`, 'stepper re-render at 2');
    assert(maxParallel(PROJECT) === 2, `max_parallel after − is ${maxParallel(PROJECT)}`);
    assert(maxParallel(OTHER) === otherBefore, 'other project max_parallel changed');
    has(await p.text(), 'Mahler-wide: 1 of 6 in use');
    await p.shot('parallel-minus');
  });

  step('e-pause-resume-project', async () => {
    await p.overview(projectUrl);
    await p.click('[data-act="pause_project"]');
    await p.waitFor(`!![...document.querySelectorAll('[data-act="resume_project"]')].find(e => e.getClientRects().length)`, 'Resume project button');
    let t = await p.text();
    has(t, 'Retry batch'); // running item still listed as active
    const opts = await p.ev(`[...document.querySelectorAll('[data-project-scope-switcher] option')].map(o => o.textContent)`);
    assert(opts.some((o) => o.includes(`${PROJECT} · paused`)), `switcher lacks paused status: ${JSON.stringify(opts)}`);
    await p.shot('project-paused');
    await p.click('[data-act="resume_project"]');
    await p.waitFor(`!![...document.querySelectorAll('[data-act="pause_project"]')].find(e => e.getClientRects().length)`, 'Pause project button');
    has(await p.text(), 'Retry batch');
    assert(eventKinds().includes('project_pause') && eventKinds().includes('project_resume'), 'pause/resume events missing');
    await p.shot('project-resumed');
  });

  step('f-dark-mode-overview', async () => {
    await p.cdp.send('Emulation.setEmulatedMedia',
      { features: [{ name: 'prefers-color-scheme', value: 'dark' }] }, p.sid);
    await p.overview(projectUrl);
    assert(await p.ev(`matchMedia('(prefers-color-scheme: dark)').matches`), 'dark media not emulated');
    await p.shot('overview-dark');
    await p.cdp.send('Emulation.setEmulatedMedia', { features: [] }, p.sid);
  });

  let allOk = true;
  for (const [name, fn] of steps) { // a failed step is reported, then the rest still run
    try { await fn(); console.log(`STEP PASS ${L}: ${name}`); }
    catch (err) {
      allOk = false;
      console.log(`STEP FAIL ${L}: ${name}: ${err.message}`);
      await p.shot(`FAILED-${name.split('-')[0]}`).catch(() => {});
    }
  }
  return allOk;
}

async function runSixViews(p) {
  const L = p.layout;
  const nav = ['running', 'needs', 'capacity', 'bottlenecks', 'backlog', 'built', 'more'];
  let allOk = true;
  async function step(name, fn) {
    try { await fn(); console.log(`STEP PASS ${L}: six-view-${name}`); }
    catch (err) { allOk = false; console.log(`STEP FAIL ${L}: six-view-${name}: ${err.message}`); }
  }
  await step('running-details', async () => {
    await p.goto(baseUrl);
    await p.section('running');
    const actual = await p.ev(`Array.from(document.querySelectorAll(${JSON.stringify(L === 'phone' ? '.tabbar [data-tab-go]' : '.rail .rail-i[data-go]')})).map(e => e.dataset.${L === 'phone' ? 'tabGo' : 'go'})`);
    assert(JSON.stringify(actual) === JSON.stringify(nav), `navigation ${JSON.stringify(actual)}`);
    has(await p.text(), 'Retry batch');
    assert(await p.ev(`document.querySelector('.running-rows details')?.open === false`), 'Running details not initially closed');
    await p.click('.running-rows details summary');
    assert(await p.ev(`document.querySelector('.running-rows details')?.open === true`), 'Running details did not open');
  });
  await step('needs-answer-undo', async () => {
    await p.section('needs');
    const card = `[data-need="${PROJECT}#2"]`;
    has(await p.ev(`document.querySelector(${JSON.stringify(card)}).innerText`), 'Drive scope');
    await p.ev(`(() => { const i = document.querySelector(${JSON.stringify(card + ' input')}); i.value = 'Use drive.file'; i.dispatchEvent(new Event('input', {bubbles:true})); })()`);
    await p.click(`${card} [aria-label="Send answer"]`);
    await p.waitFor(`document.querySelector(${JSON.stringify(card)})?.innerText.includes('You said: Use drive.file')`, 'answer shown');
    await p.click(`${card} [data-act="answer_undo"]`);
    await p.waitFor(`document.querySelector(${JSON.stringify(card)})?.innerText.includes('Drive scope: drive.readonly or drive.file?')`, 'original question after Undo');
  });
  await step('capacity', async () => {
    await p.section('capacity');
    assert((await p.ev(`document.querySelector('.cap-headline')?.innerText.length`)) > 0, 'capacity headline missing');
    assert(await p.ev(`document.querySelector('[data-need-details="cap-all"]')?.open === false`), 'capacity details not closed');
    await p.click('[data-need-details="cap-all"] summary');
    assert(await p.ev(`document.querySelector('[data-need-details="cap-all"]')?.open === true`), 'capacity details did not open');
  });
  await step('bottlenecks', async () => {
    await p.section('bottlenecks');
    assert(await p.count('[data-bottleneck]') > 0, 'fixture has no bottleneck');
    await p.click('[data-bottleneck] details summary');
    assert(await p.ev(`document.querySelector('[data-bottleneck] details')?.open === true`), 'bottleneck details did not open');
  });
  await step('backlog-reorder-and-attachment', async () => {
    await p.section('backlog');
    if (L === 'desktop') {
      const overlap = await p.ev(`(() => {
        const rows = [...document.querySelectorAll('.backlog-row[data-backlog-held]')];
        const visible = rows.filter(row => row.getClientRects().length && row.querySelector('div > a'));
        if (!visible.length) return 'no visible held row with a link';
        for (const row of visible) {
          const link = row.querySelector('div > a');
          const title = link.nextElementSibling;
          if (!title) return 'held row missing title';
          const rects = el => {
            const range = document.createRange();
            range.selectNodeContents(el);
            return [...range.getClientRects()].filter(r => r.width && r.height);
          };
          for (const a of rects(link)) for (const b of rects(title)) {
            if (a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom)
              return 'held ref overlaps title: ' + link.textContent;
          }
        }
        return '';
      })()`);
      assert(!overlap, overlap);
    }
    const order = () => p.ev(`Array.from(document.querySelectorAll('.backlog-row [data-act="queue_move"][data-direction="up"]')).map(e => e.dataset.project + '#' + e.dataset.number)`);
    const before = await order();
    const movable = await p.ev(`(() => { const b = [...document.querySelectorAll('.backlog-row [data-act="queue_move"][data-direction="up"]')].find(e => e.dataset.project === ${JSON.stringify(PROJECT)} && !e.disabled); return b && b.dataset.number; })()`);
    assert(movable, `no movable fixture item: ${JSON.stringify(before)}`);
    await p.click(`[data-act="queue_move"][data-project="${PROJECT}"][data-number="${movable}"][data-direction="up"]`);
    await p.waitFor(`JSON.stringify(Array.from(document.querySelectorAll('.backlog-row [data-act="queue_move"][data-direction="up"]')).map(e => e.dataset.project + '#' + e.dataset.number)) !== ${JSON.stringify(JSON.stringify(before))}`, 'backlog order change');
    await p.click(`[data-act="queue_move"][data-project="${PROJECT}"][data-number="${movable}"][data-direction="down"]`);
    await p.waitFor(`JSON.stringify(Array.from(document.querySelectorAll('.backlog-row [data-act="queue_move"][data-direction="up"]')).map(e => e.dataset.project + '#' + e.dataset.number)) === ${JSON.stringify(JSON.stringify(before))}`, 'backlog order restored');
    const title = `Journey attachment ${L}`;
    await p.ev(`(() => {
      const cap = document.querySelector('[data-backlog-add]');
      const ta = cap.querySelector('textarea'); ta.value = ${JSON.stringify(title)}; ta.dispatchEvent(new Event('input', {bubbles:true}));
      const sel = cap.querySelector('[data-capture-select]'); sel.value = ${JSON.stringify(PROJECT)}; sel.dispatchEvent(new Event('change', {bubbles:true}));
      const input = cap.querySelector('.attach-in'), files = new DataTransfer();
      files.items.add(new File([Uint8Array.from([137,80,78,71,13,10,26,10])], 'journey.png', {type:'image/png'}));
      input.files = files.files; input.dispatchEvent(new Event('change', {bubbles:true}));
    })()`);
    await p.waitFor(`!!document.querySelector('[data-backlog-add] .attach-id')?.value`, 'attachment uploaded');
    const attachment = await p.ev(`document.querySelector('[data-backlog-add] .attach-id').value`);
    assert(existsSync(join(home, 'attachments', attachment)), 'uploaded file missing');
    await p.click('[data-backlog-add] [data-act="capture"]');
    await p.waitFor(`document.querySelector('.backlog-list')?.innerText.includes(${JSON.stringify(title)})`, 'captured backlog item');
    const captures = dbRows("SELECT payload FROM console_actions WHERE kind='capture' AND project=?", PROJECT).map(r => JSON.parse(r.payload));
    assert(captures.filter(r => r.text === title && r.attachment === attachment).length === 1, 'capture did not retain attachment exactly once');
  });
  await step('built-disclosure-and-report', async () => {
    await p.section('built');
    const names = ['Review follow-up: journey example', 'Verify remaining completion criteria for #70'];
    const list = '[data-small-list]';
    const history = await p.ev(`Array.from(document.querySelectorAll('.built-row:not([data-small-list] .built-row) .t')).map(e => e.innerText)`);
    assert(history.indexOf('Journey report desktop') >= 0 &&
      history.indexOf('Journey report desktop') < history.indexOf('Journey report phone'), `history not newest first: ${JSON.stringify(history)}`);
    assert(await p.count('.day') >= 2, 'Built history not grouped by day');
    assert(await p.ev(`document.querySelector(${JSON.stringify(list)})?.hidden === true`), 'small fixes not hidden by default');
    for (const name of names) lacks(await p.text(), name);
    await p.click('[data-small-toggle]');
    assert(await p.ev(`document.querySelector(${JSON.stringify(list)})?.hidden === false`), 'small fixes did not open');
    const rows = await p.ev(`Array.from(document.querySelectorAll('[data-small-list] .built-row .t')).map(e => e.innerText)`);
    assert(JSON.stringify(rows.sort()) === JSON.stringify(names.sort()), `unexpected small fixes ${JSON.stringify(rows)}`);
    const num = L === 'desktop' ? 70 : 71;
    const ref = `${OTHER}#${num}`;
    await p.click(`[data-wrong="${ref}"]`);
    await p.ev(`(() => { const i = document.querySelector(${JSON.stringify(`[data-wrong-field="${ref}"] input`)}); i.value = 'Journey report'; i.dispatchEvent(new Event('input', {bubbles:true})); })()`);
    await p.click(`[data-wrong-field="${ref}"] [data-act="uat_fail"]`);
    await p.waitFor(`document.querySelector(${JSON.stringify(`[data-uat="${ref}"]`)})?.innerText.includes('Failure report queued')`, 'failure report queued');
    assert(dbRows("SELECT id FROM console_actions WHERE kind='uat_fail' AND project=? AND number=?", OTHER, num).length === 1, 'failure report was not queued once');
    assert(await p.count('.view-built [data-act="uat_pass"], .tabv-built [data-act="uat_pass"]') === 0, 'Built has a Pass control');
    assert(await p.ev(`![...document.querySelectorAll('.view-built button, .tabv-built button')].some(e => /^(Pass|Fail)$/.test(e.innerText.trim()))`), 'Built has a verdict control');
  });
  await step('more', async () => {
    await p.section('more');
    has(await p.text(), 'Projects', 'Settings');
  });
  console.log(allOk ? `SIX-VIEW PASS ${L}` : `SIX-VIEW FAIL ${L}`);
  return allOk;
}

const LAYOUTS = [
  ['desktop', { width: 1280, height: 900, mobile: false }],
  ['phone', { width: 390, height: 844, mobile: true }],
];

let chrome, ok = true;
try {
  chrome = await launchChrome();
  const cdp = await Cdp.open(chrome.wsUrl);
  for (const [layout, vp] of LAYOUTS) {
    const { targetId } = await cdp.send('Target.createTarget', { url: 'about:blank' });
    const { sessionId } = await cdp.send('Target.attachToTarget', { targetId, flatten: true });
    await cdp.send('Page.enable', {}, sessionId);
    await cdp.send('Runtime.enable', {}, sessionId);
    await cdp.send('Emulation.setDeviceMetricsOverride',
      { width: vp.width, height: vp.height, deviceScaleFactor: 1, mobile: vp.mobile }, sessionId);
    if (vp.mobile) await cdp.send('Emulation.setTouchEmulationEnabled', { enabled: true }, sessionId);
    const page = new Page(cdp, sessionId, layout);
    ok = (await runJourney(page)) && ok;
    await cdp.send('Target.closeTarget', { targetId });
  }
  for (const [layout, vp] of LAYOUTS) {
    const { targetId } = await cdp.send('Target.createTarget', { url: 'about:blank' });
    const { sessionId } = await cdp.send('Target.attachToTarget', { targetId, flatten: true });
    await cdp.send('Page.enable', {}, sessionId);
    await cdp.send('Runtime.enable', {}, sessionId);
    await cdp.send('Emulation.setDeviceMetricsOverride',
      { width: vp.width, height: vp.height, deviceScaleFactor: 1, mobile: vp.mobile }, sessionId);
    if (vp.mobile) await cdp.send('Emulation.setTouchEmulationEnabled', { enabled: true }, sessionId);
    ok = (await runSixViews(new Page(cdp, sessionId, layout))) && ok;
    await cdp.send('Target.closeTarget', { targetId });
  }
} catch (err) {
  console.log(`JOURNEY ERROR: ${err.message}`);
  ok = false;
} finally {
  if (chrome) { chrome.proc.kill(); try { rmSync(chrome.profile, { recursive: true, force: true, maxRetries: 5 }); } catch { /* Chrome still flushing */ }; }
}
console.log(ok ? 'JOURNEY PASS' : 'JOURNEY FAIL');
process.exit(ok ? 0 : 1);
