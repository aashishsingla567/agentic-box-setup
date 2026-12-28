// One-time: copy the Google session out of the everyday Brave profile into a
// dedicated automation profile that uses the "basic" password store, so the
// daily job doesn't depend on gnome-keyring (macOS: Keychain) being unlocked or
// Brave being closed. On macOS --use-mock-keychain plays the role of the basic
// password store.
import { chromium } from 'playwright-core';
import { cpSync, existsSync, mkdtempSync, rmSync } from 'node:fs';
import { homedir, tmpdir } from 'node:os';
import { join } from 'node:path';
import { BRAVE, MAC, launchHuman } from './browser.ts';
import { loadTailnetEnv } from './env.ts';

const env = loadTailnetEnv();
for (const [key, value] of Object.entries(env)) {
  if (value !== undefined && process.env[key] === undefined) {
    process.env[key] = value;
  }
}

const SRC =
  env.BRAVE_USER_DATA ??
  join(homedir(), MAC ? 'Library/Application Support/BraveSoftware/Brave-Browser' : '.config/BraveSoftware/Brave-Browser');
const SRC_PROFILE = env.BRAVE_PROFILE ?? 'Default';
const PROFILE = join(import.meta.dirname, 'profile');

const tmp = mkdtempSync(join(tmpdir(), 'brave-seed-'));
try {
  cpSync(join(SRC, 'Local State'), join(tmp, 'Local State'));
  cpSync(join(SRC, SRC_PROFILE), join(tmp, 'Default'), {
    recursive: true,
    filter: (p) => !/(Cache|Code Cache|GPUCache|Service Worker|Singleton)/.test(p),
  });

  // Same binary + keyring (macOS: Keychain "Brave Safe Storage") as everyday
  // Brave, so it can decrypt the cookies.
  const src = await chromium.launchPersistentContext(tmp, {
    executablePath: BRAVE,
    headless: true,
    ignoreDefaultArgs: ['--password-store=basic', '--use-mock-keychain'],
  });
  let cookies;
  try {
    cookies = (await src.cookies()).filter((c) => /(^|\.)google\.[a-z.]+$/.test(c.domain));
  } finally {
    await src.close();
  }
  const sid = cookies.find((c) => c.name === 'SID');
  if (!sid?.value) throw new Error(`No decryptable Google SID cookie found in Brave ${SRC_PROFILE} profile`);

  if (existsSync(PROFILE)) rmSync(PROFILE, { recursive: true });
  const dst = await launchHuman(PROFILE);
  try {
    await dst.addCookies(cookies);
    const page = await dst.newPage();
    await page.goto('https://myaccount.google.com/', { waitUntil: 'domcontentloaded' });
    const landed = page.url();
    console.log(`seeded ${cookies.length} cookies; myaccount landed on ${landed}`);
    if (new URL(landed).hostname !== 'myaccount.google.com') {
      throw new Error('everyday Brave is not signed in to Google either');
    }
  } finally {
    await dst.close();
  }
} finally {
  rmSync(tmp, { recursive: true, force: true });
}
