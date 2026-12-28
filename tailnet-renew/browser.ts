// Launch settings for any browser that talks to Google. Headless Brave reports
// itself as "HeadlessChrome" with navigator.webdriver=true, and Google revokes
// sessions that look like that, so run it headed (under Xvfb when scheduled)
// without Playwright's automation markers.
import { chromium, type BrowserContext, type LaunchOptions, type Page } from 'playwright-core';
import { spawn } from 'node:child_process';
import { existsSync, readFileSync, rmSync } from 'node:fs';
import { join } from 'node:path';

export const MAC = process.platform === 'darwin';
export const BRAVE =
  process.env.BRAVE_BIN ??
  (MAC ? '/Applications/Brave Browser.app/Contents/MacOS/Brave Browser' : '/opt/brave.com/brave/brave');

export const humanLaunch = {
  executablePath: BRAVE,
  headless: false,
  viewport: { width: 1280, height: 800 },
  ignoreDefaultArgs: ['--enable-automation'],
  args: ['--disable-blink-features=AutomationControlled', '--window-size=1280,900'],
} satisfies LaunchOptions & { viewport: { width: number; height: number } };

// Opens the persistent profile `dir` headed and returns its BrowserContext.
export function launchHuman(dir: string): Promise<BrowserContext> {
  return MAC ? launchHiddenMac(dir) : chromium.launchPersistentContext(dir, humanLaunch);
}

// macOS has no Xvfb, and Brave activates itself whenever it shows a window
// (whatever `open -g` or the window position says; macOS also drags
// offscreen windows back on screen). So start it with no window, keep
// re-hiding the app (which hands focus straight back), and drive it over CDP.
const HIDER = `ObjC.import('AppKit');
function run(argv) {
  const end = Date.now() + 600e3;
  while (Date.now() < end) {
    const app = $.NSRunningApplication.runningApplicationWithProcessIdentifier(Number(argv[0]));
    if (!app.isNil() && !app.hidden) app.hide;
    delay(0.02);
  }
}`;

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function readDebugPort(portFile: string): number {
  const firstLine = readFileSync(portFile, 'utf8').split('\n')[0]?.trim();
  if (!firstLine || !/^\d+$/.test(firstLine)) {
    throw new Error(`Invalid DevToolsActivePort contents in ${portFile}`);
  }
  return Number(firstLine);
}

async function launchHiddenMac(dir: string): Promise<BrowserContext> {
  const portFile = join(dir, 'DevToolsActivePort');
  rmSync(portFile, { force: true });
  // Otherwise the first window brings back last run's tabs, replaying stale OIDC URLs.
  rmSync(join(dir, 'Default', 'Sessions'), { recursive: true, force: true });
  const brave = spawn(
    BRAVE,
    [
      `--user-data-dir=${dir}`,
      '--remote-debugging-port=0',
      '--no-startup-window',
      // Same cookie encryption Playwright's own launch uses, so seeded cookies decrypt.
      '--use-mock-keychain',
      '--password-store=basic',
      '--no-first-run',
      '--no-default-browser-check',
      // Hidden windows count as occluded; keep pages "visible" and timers running.
      '--disable-backgrounding-occluded-windows',
      '--disable-renderer-backgrounding',
      '--disable-background-timer-throttling',
      ...humanLaunch.args,
      '--window-position=-3000,-3000',
    ],
    { stdio: 'ignore' },
  );
  if (brave.pid === undefined) {
    brave.kill();
    throw new Error(`Failed to spawn Brave binary: ${BRAVE}`);
  }
  const hider = spawn('osascript', ['-l', 'JavaScript', '-e', HIDER, String(brave.pid)], { stdio: 'ignore' });
  const exited = new Promise<void>((resolve) => {
    brave.once('exit', () => resolve());
  });
  const kill = (): void => {
    hider.kill();
    brave.kill();
  };
  try {
    const end = Date.now() + 30_000;
    while (!existsSync(portFile)) {
      if (Date.now() > end || brave.exitCode !== null) {
        throw new Error(`Brave didn't start (is another instance using ${dir}?)`);
      }
      await sleep(250);
    }
    const port = readDebugPort(portFile);
    const browser = await chromium.connectOverCDP(`http://127.0.0.1:${port}`);
    const ctx = browser.contexts()[0];
    if (!ctx) {
      throw new Error('Brave returned no default browser context');
    }
    // Playwright's newPage ignores --window-position; open windows as far offscreen as
    // macOS allows, so the moment before the hider catches them shows at most an edge.
    ctx.newPage = async (): Promise<Page> => {
      const cdp = await browser.newBrowserCDPSession();
      let targetId: string;
      try {
        ({ targetId } = await cdp.send('Target.createTarget', {
          url: 'about:blank',
          newWindow: true,
          left: -3000,
          top: 0,
          width: 1280,
          height: 900,
        }));
      } finally {
        await cdp.detach().catch(() => {});
      }
      const waitEnd = Date.now() + 10_000;
      while (Date.now() < waitEnd) {
        for (const page of ctx.pages()) {
          const s = await ctx.newCDPSession(page);
          const { targetInfo } = await s.send('Target.getTargetInfo');
          await s.detach();
          if (targetInfo.targetId === targetId) return page;
        }
        await sleep(100);
      }
      throw new Error('new Brave page never showed up');
    };
    // Disconnecting would leave Brave running; quit it and wait so the profile is unlocked.
    ctx.close = async (): Promise<void> => {
      const cdp = await browser.newBrowserCDPSession().catch(() => null);
      await cdp?.send('Browser.close').catch(() => {});
      let timer: ReturnType<typeof setTimeout> | undefined;
      await Promise.race([
        exited,
        new Promise<void>((resolve) => {
          timer = setTimeout(resolve, 10_000);
        }),
      ]);
      if (timer !== undefined) clearTimeout(timer);
      kill();
    };
    return ctx;
  } catch (e) {
    kill();
    throw e;
  }
}
