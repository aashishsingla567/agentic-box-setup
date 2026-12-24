// Re-authenticates this node against an OIDC-backed Headscale/Tailscale control
// server using a dedicated Brave profile that holds the Google session.
import { chromium } from 'playwright-core';
import { execFileSync } from 'node:child_process';
import { humanLaunch } from './browser.mjs';
import { loadCredentials, signInStep } from './google-login.mjs';
import { appendFileSync, chmodSync, mkdirSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

const ACCOUNT = process.env.TAILNET_ACCOUNT ?? '';
const DIR = import.meta.dirname;
const PROFILE = join(DIR, 'profile');
const SHOTS = join(DIR, 'shots');
const SOCK = '/var/run/tailscale/tailscaled.sock';
const RENEW_WITHIN_HOURS = Number(process.env.TAILNET_RENEW_WITHIN_HOURS ?? 30);
const LOG = join(DIR, 'renew.log');

function redactUrl(raw) {
  try {
    return `${new URL(raw).host}/...`;
  } catch {
    return 'auth-url';
  }
}

function log(...a) {
  const line = [new Date().toISOString(), ...a].join(' ');
  console.log(line);
  try {
    appendFileSync(LOG, line + '\n', { mode: 0o600 });
  } catch {}
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const status = () => JSON.parse(execFileSync('tailscale', ['status', '--json', '--peers=false'], { encoding: 'utf8' }));

function notify(msg) {
  try {
    const when = new Date().toLocaleString();
    const text = msg.replace(/https?:\/\/\S+/g, (u) => {
      try { return new URL(u).host + '/...'; } catch { return 'auth-url'; }
    });
    execFileSync('notify-send', ['-u', 'critical', `Tailnet auth renew failed (${when})`, `${text}\nDetails: ${LOG}`], { timeout: 3000 });
  } catch {}
}

async function waitFor(fn, timeoutMs, what) {
  const end = Date.now() + timeoutMs;
  while (Date.now() < end) {
    const v = fn();
    if (v) return v;
    await sleep(1000);
  }
  throw new Error(`timed out waiting for ${what}`);
}

class SessionLost extends Error {}

async function driveBrowser(authURL) {
  const ctx = await chromium.launchPersistentContext(PROFILE, humanLaunch);
  const page = await ctx.newPage();
  try {
    await page.goto(authURL, { waitUntil: 'domcontentloaded' });
    const creds = loadCredentials();
    const steps = {};
    const deadline = Date.now() + 180_000;
    while (Date.now() < deadline) {
      await page.waitForLoadState('domcontentloaded').catch(() => {});
      const url = new URL(page.url());
      if (url.hostname !== 'accounts.google.com') {
        await page.waitForLoadState('networkidle').catch(() => {});
        const body = (await page.locator('body').innerText().catch(() => '')).trim();
        log(`left Google, now on ${url.origin}${url.pathname}: ${body.slice(0, 200).replace(/\s+/g, ' ')}`);
        return;
      }
      if (url.pathname.includes('/signin/rejected')) {
        throw new SessionLost('Google rejected the automated browser');
      }
      if (creds) {
        if (!ACCOUNT) throw new Error('TAILNET_ACCOUNT is required for automated Google sign-in');
        const step = await signInStep(page, ACCOUNT, creds, () => log('waiting up to 150s for the Google phone prompt'));
        if (step) {
          steps[step] = (steps[step] ?? 0) + 1;
          if (steps[step] > 2) throw new Error(`Google sign-in keeps asking for: ${step}`);
          log(`signing in: ${step}`);
          await page.waitForLoadState('networkidle').catch(() => {});
          continue;
        }
      } else if (url.pathname.includes('/signin/identifier')) {
        throw new SessionLost('Google is asking for an email address: the automation profile was signed out');
      } else if (await page.locator('input[type=password]').isVisible().catch(() => false)) {
        throw new SessionLost('Google is asking for a password: the automation profile was signed out');
      }
      if (ACCOUNT) {
        const account = page
          .locator(`[data-identifier="${ACCOUNT}"], [data-email="${ACCOUNT}"]`)
          .or(page.getByText(ACCOUNT, { exact: true }))
          .first();
        if (await account.isVisible().catch(() => false)) {
          log('choosing account');
          await account.click();
          await page.waitForURL((u) => !u.pathname.includes('accountchooser'), { timeout: 20_000 }).catch(() => {});
          continue;
        }
      }
      const consent = page.getByRole('button', { name: /^(Continue|Allow)$/ }).first();
      if (await consent.isVisible().catch(() => false)) {
        log('confirming consent');
        await consent.click();
        await sleep(2000);
        continue;
      }
      await sleep(1000);
    }
    throw new Error(`stuck on ${page.url()}`);
  } catch (e) {
    mkdirSync(SHOTS, { recursive: true, mode: 0o700 });
    const stamp = new Date().toISOString().replace(/[:.]/g, '-');
    const shotPath = join(SHOTS, `${stamp}.png`);
    await page.screenshot({ path: shotPath, fullPage: true }).catch(() => {});
    try {
      chmodSync(shotPath, 0o600);
    } catch {}
    writeFileSync(join(SHOTS, `${stamp}.html`), await page.content().catch(() => ''), { mode: 0o600 });
    throw e;
  } finally {
    await ctx.close();
  }
}

try {
  const before = status();
  const oldExpiry = before.Self?.KeyExpiry;
  log(`state=${before.BackendState} keyExpiry=${oldExpiry}`);
  const hoursLeft = oldExpiry ? (Date.parse(oldExpiry) - Date.now()) / 3.6e6 : Infinity;
  if (before.BackendState === 'Running' && hoursLeft > RENEW_WITHIN_HOURS && !process.env.FORCE) {
    log(`${Number.isFinite(hoursLeft) ? hoursLeft.toFixed(1) + 'h' : 'no expiry'} left, nothing to do`);
    process.exit(0);
  }

  execFileSync('curl', ['-sf', '--unix-socket', SOCK, '-X', 'POST', '-H', 'Sec-Tailscale: localapi',
    'http://local-tailscaled.sock/localapi/v0/login-interactive']);
  const authURL = await waitFor(() => status().AuthURL, 30_000, 'auth URL');
  log(`auth URL ${redactUrl(authURL)}`);

  try {
    await driveBrowser(authURL);
  } catch (e) {
    if (!(e instanceof SessionLost)) throw e;
    log(`${e.message}; re-seeding from everyday Brave and retrying`);
    try {
      execFileSync(process.execPath, [join(DIR, 'seed.mjs')], { cwd: DIR, stdio: 'inherit', timeout: 180_000 });
    } catch {
      throw new Error(`${e.message}, and re-seeding failed. Sign in to ${ACCOUNT || 'your Google account'} in Brave, then run seed.`);
    }
    await driveBrowser(status().AuthURL ?? authURL);
  }

  const after = await waitFor(() => {
    const s = status();
    return s.BackendState === 'Running' && s.Self?.KeyExpiry && s.Self.KeyExpiry !== oldExpiry ? s : null;
  }, 60_000, 'node to come back Running with a new key expiry');
  log(`renewed: state=${after.BackendState} keyExpiry=${after.Self.KeyExpiry}`);
} catch (e) {
  log(`FAILED: ${e.message}`);
  notify(e.message);
  process.exit(1);
}
