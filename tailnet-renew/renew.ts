// Re-authenticates this node against Headscale (Google OIDC) using a dedicated
// Brave profile that holds the Google session. Run every few hours by a systemd
// user timer (macOS: a launchd LaunchAgent). If Google has signed that profile
// out, it signs in again with the stored password and authenticator code
// (google-login.ts); without those it re-copies the session from everyday
// Brave (seed.ts) and retries once.
import { execFileSync } from 'node:child_process';
import { appendFileSync, mkdirSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { MAC, launchHuman } from './browser.ts';
import { checkBunVersion, defaultConfigFile, loadTailnetEnv } from './env.ts';
import { loadCredentials, signInStep, type SignInStep } from './google-login.ts';

const env = loadTailnetEnv();
for (const [key, value] of Object.entries(env)) {
  if (value !== undefined && process.env[key] === undefined) {
    process.env[key] = value;
  }
}

const ACCOUNT = env.TAILNET_ACCOUNT;
const DIR = import.meta.dirname;
const PROFILE = join(DIR, 'profile');
const SHOTS = join(DIR, 'shots');
const SOCK = '/var/run/tailscale/tailscaled.sock';
// The macOS GUI app doesn't put `tailscale` on PATH; its bundle binary doubles as the CLI,
// but under launchd (no TERM) it tries to start the GUI unless told otherwise.
const TAILSCALE =
  env.TAILSCALE_BIN ?? (MAC ? '/Applications/Tailscale.app/Contents/MacOS/Tailscale' : 'tailscale');
if (MAC) process.env.TAILSCALE_BE_CLI = '1';

const renewHoursRaw = Number.parseFloat(env.TAILNET_RENEW_WITHIN_HOURS ?? '30');
const RENEW_WITHIN_HOURS = Number.isFinite(renewHoursRaw) && renewHoursRaw > 0 ? renewHoursRaw : 30;

const LOG = join(DIR, 'renew.log');

interface TailscaleSelf {
  readonly KeyExpiry?: string;
}

interface TailscaleStatus {
  readonly BackendState: string;
  readonly AuthURL?: string;
  readonly Self?: TailscaleSelf;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function parseTailscaleStatus(raw: unknown): TailscaleStatus {
  if (!isRecord(raw) || typeof raw.BackendState !== 'string') {
    throw new Error('Unexpected tailscale status JSON: missing string BackendState');
  }
  const authURL = raw.AuthURL;
  if (authURL !== undefined && typeof authURL !== 'string') {
    throw new Error('Unexpected tailscale status JSON: AuthURL must be a string');
  }
  const selfRaw = raw.Self;
  let self: TailscaleSelf | undefined;
  if (selfRaw !== undefined && selfRaw !== null) {
    if (!isRecord(selfRaw)) {
      throw new Error('Unexpected tailscale status JSON: Self must be an object');
    }
    const keyExpiry = selfRaw.KeyExpiry;
    if (keyExpiry !== undefined && typeof keyExpiry !== 'string') {
      throw new Error('Unexpected tailscale status JSON: Self.KeyExpiry must be a string');
    }
    self = keyExpiry === undefined ? {} : { KeyExpiry: keyExpiry };
  }
  return {
    BackendState: raw.BackendState,
    ...(authURL === undefined ? {} : { AuthURL: authURL }),
    ...(self === undefined ? {} : { Self: self }),
  };
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

// The user journal isn't persistent on every box, so keep our own history too.
function log(...parts: string[]): void {
  const line = [new Date().toISOString(), ...parts].join(' ');
  console.log(line);
  try {
    appendFileSync(LOG, line + '\n');
  } catch {}
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function status(): TailscaleStatus {
  const raw: unknown = JSON.parse(
    execFileSync(TAILSCALE, ['status', '--json', '--peers=false'], { encoding: 'utf8' }),
  );
  return parseTailscaleStatus(raw);
}

function notify(msg: string): void {
  try {
    const when = new Date().toLocaleString();
    // Strip URLs: they're one-shot OAuth links that 400 if clicked later.
    const text = msg.replace(/https?:\/\/\S+/g, (u) => new URL(u).host + '/…');
    const title = `Tailnet auth renew failed (${when})`;
    if (MAC) {
      // Pass strings as argv so quotes in the message can't break the script.
      execFileSync('osascript', [
        '-e',
        'on run a',
        '-e',
        'display notification (item 2 of a) with title (item 1 of a) sound name "Basso"',
        '-e',
        'end run',
        title,
        `${text} Details: ${LOG}`,
      ]);
    } else {
      execFileSync('notify-send', ['-u', 'critical', title, `${text}\nDetails: ${LOG}`]);
    }
  } catch {}
}

async function waitFor<T>(fn: () => T | null | undefined, timeoutMs: number, what: string): Promise<T> {
  const end = Date.now() + timeoutMs;
  while (Date.now() < end) {
    const v = fn();
    if (v !== null && v !== undefined) return v;
    await sleep(1000);
  }
  throw new Error(`timed out waiting for ${what}`);
}

class SessionLost extends Error {}

async function driveBrowser(authURL: string, account: string): Promise<void> {
  const ctx = await launchHuman(PROFILE);
  const page = await ctx.newPage();
  try {
    await page.goto(authURL, { waitUntil: 'domcontentloaded' });
    const creds = loadCredentials(env.TAILNET_CREDS_DIR);
    const steps: Partial<Record<SignInStep, number>> = {};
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
        throw new SessionLost('Google rejected the automated browser ("Couldn\'t sign you in")');
      }
      if (creds) {
        const step = await signInStep(page, account, creds, () =>
          log('waiting up to 150s for the Google prompt on your phone'),
        );
        if (step) {
          // A step that keeps coming back means a wrong password or code.
          const count = (steps[step] ?? 0) + 1;
          steps[step] = count;
          if (count > 2) throw new Error(`Google sign-in keeps asking for: ${step}`);
          log(`signing in: ${step}`);
          await page.waitForLoadState('networkidle').catch(() => {});
          continue;
        }
      } else if (url.pathname.includes('/signin/identifier')) {
        throw new SessionLost('Google is asking for an email address: the automation profile was signed out');
      } else if (await page.locator('input[type=password]').isVisible().catch(() => false)) {
        throw new SessionLost('Google is asking for a password: the automation profile was signed out');
      }
      const accountEl = page
        .locator(`[data-identifier="${account}"], [data-email="${account}"]`)
        .or(page.getByText(account, { exact: true }))
        .first();
      if (await accountEl.isVisible().catch(() => false)) {
        log('choosing account');
        await accountEl.click();
        await page.waitForURL((u) => !u.pathname.includes('accountchooser'), { timeout: 20_000 }).catch(() => {});
        continue;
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
    mkdirSync(SHOTS, { recursive: true });
    const stamp = new Date().toISOString().replace(/[:.]/g, '-');
    await page.screenshot({ path: join(SHOTS, `${stamp}.png`), fullPage: true }).catch(() => {});
    writeFileSync(join(SHOTS, `${stamp}.html`), await page.content().catch(() => ''));
    throw e;
  } finally {
    await ctx.close();
  }
}

try {
  if (!ACCOUNT) {
    throw new Error(
      `TAILNET_ACCOUNT is not set. Run \`bun run setup\` or add TAILNET_ACCOUNT to ${defaultConfigFile()}.`,
    );
  }
  const bunCheck = checkBunVersion();
  if (!bunCheck.ok) {
    throw new Error(bunCheck.message ?? 'Unsupported Bun version');
  }

  const before = status();
  const oldExpiry = before.Self?.KeyExpiry;
  log(`state=${before.BackendState} keyExpiry=${oldExpiry ?? 'none'}`);
  // Headscale issues 48h keys; the timer fires every few hours and only renews
  // inside this window, leaving several retries before the key actually lapses.
  const hoursLeft = oldExpiry === undefined ? NaN : (Date.parse(oldExpiry) - Date.now()) / 3.6e6;
  if (
    before.BackendState === 'Running' &&
    Number.isFinite(hoursLeft) &&
    hoursLeft > RENEW_WITHIN_HOURS &&
    !process.env.FORCE
  ) {
    log(`${hoursLeft.toFixed(1)}h left, nothing to do`);
    process.exit(0);
  }

  // The macOS app's LocalAPI has no fixed socket (it's a random localhost port
  // with a password), so ask its CLI to make the same call.
  if (MAC) {
    execFileSync(TAILSCALE, ['debug', 'localapi', 'POST', 'login-interactive'], { stdio: 'pipe' });
  } else {
    execFileSync('curl', [
      '-sf',
      '--unix-socket',
      SOCK,
      '-X',
      'POST',
      '-H',
      'Sec-Tailscale: localapi',
      'http://local-tailscaled.sock/localapi/v0/login-interactive',
    ]);
  }
  // tailscaled clears AuthURL once a login completes, so any URL present now is current.
  const authURL = await waitFor(() => {
    const url = status().AuthURL;
    return url ? url : null;
  }, 30_000, 'auth URL');
  log(`auth URL ${authURL}`);

  try {
    await driveBrowser(authURL, ACCOUNT);
  } catch (e) {
    if (!(e instanceof SessionLost)) throw e;
    log(`${e.message}; re-seeding from everyday Brave and retrying`);
    try {
      execFileSync(process.execPath, [join(DIR, 'seed.ts')], { cwd: DIR, stdio: 'inherit', timeout: 180_000 });
    } catch {
      throw new Error(
        `${e.message}, and re-seeding failed. Sign in to ${ACCOUNT} in Brave, then run \`${process.execPath} seed.ts\`.`,
      );
    }
    const latestAuthURL = status().AuthURL;
    await driveBrowser(latestAuthURL ? latestAuthURL : authURL, ACCOUNT);
  }

  const after = await waitFor(() => {
    const s = status();
    return s.BackendState === 'Running' && s.Self?.KeyExpiry && s.Self.KeyExpiry !== oldExpiry ? s : null;
  }, 60_000, 'node to come back Running with a new key expiry');
  log(`renewed: state=${after.BackendState} keyExpiry=${after.Self?.KeyExpiry ?? 'none'}`);
} catch (e) {
  const message = errorMessage(e);
  log(`FAILED: ${message}`);
  notify(message);
  process.exit(1);
}
