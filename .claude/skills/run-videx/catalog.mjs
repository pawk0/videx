// Sign in to the browser catalog and screenshot pages.
//   node .claude/skills/run-videx/catalog.mjs WORKDIR [--server URL] PATH...
// Each PATH (such as / or /files?issue=missing_fragments or /files/3) is opened in turn;
// its screenshot goes to WORKDIR/shots/catalog-<n>.png and its visible text, cut to the
// lines that mention TEXT given with --grep TEXT (repeatable), is printed.
import { createRequire } from 'module';
import fs from 'fs';

const require = createRequire(import.meta.url);
const { chromium } = require('playwright'); // Preinstalled; resolves from any directory.

const args = process.argv.slice(2);
const work = args.shift();
let base = 'http://127.0.0.1:8765';
const greps = [];
const paths = [];
while (args.length) {
  const arg = args.shift();
  if (arg === '--server') base = args.shift();
  else if (arg === '--grep') greps.push(args.shift().toLowerCase());
  else paths.push(arg);
}
if (!work || !paths.length) {
  console.error('usage: catalog.mjs WORKDIR [--server URL] [--grep TEXT]... PATH...');
  process.exit(2);
}
fs.mkdirSync(`${work}/shots`, { recursive: true });
const key = fs.readFileSync(`${work}/key`, 'utf8').trim();

const browser = await chromium.launch();
const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
await page.goto(`${base}/sign-in`);
await page.fill('input[name="api_key"]', key);
await Promise.all([page.waitForNavigation(), page.press('input[name="api_key"]', 'Enter')]);
if (page.url().endsWith('/sign-in')) throw new Error('sign-in failed: wrong key or server?');
for (const [n, path] of paths.entries()) {
  const response = await page.goto(base + path);
  const shot = `${work}/shots/catalog-${n + 1}.png`;
  await page.screenshot({ path: shot, fullPage: true });
  console.log(`== ${path} -> ${response.status()} ${shot}`);
  const lines = (await page.locator('body').innerText()).split('\n').map((l) => l.trim());
  const shown = greps.length
    ? lines.filter((l) => greps.some((g) => l.toLowerCase().includes(g)))
    : lines.filter(Boolean).slice(0, 15);
  for (const line of shown) console.log(`  ${line}`);
}
await browser.close();
