// One-time: copy the Google session out of the everyday Brave profile into a
// dedicated automation profile that uses the "basic" password store, so the
// daily job doesn't depend on gnome-keyring being unlocked or Brave being closed.
import { chromium } from 'playwright-core';
import { BRAVE, humanLaunch } from './browser.mjs';
import { cpSync, mkdtempSync, rmSync, existsSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const SRC = process.env.BRAVE_USER_DATA ?? join(process.env.HOME, '.config/BraveSoftware/Brave-Browser');
const SRC_PROFILE = process.env.BRAVE_PROFILE ?? 'Default';
const PROFILE = join(import.meta.dirname, 'profile');

const tmp = mkdtempSync(join(tmpdir(), 'brave-seed-'));
try {
  cpSync(join(SRC, 'Local State'), join(tmp, 'Local State'));
  cpSync(join(SRC, SRC_PROFILE), join(tmp, 'Default'), {
    recursive: true,
    filter: (p) => !/(Cache|Code Cache|GPUCache|Service Worker|Singleton)/.test(p),
  });

  // Same binary + keyring as everyday Brave, so it can decrypt the cookies.
  const src = await chromium.launchPersistentContext(tmp, {
    executablePath: BRAVE,
    headless: true,
    ignoreDefaultArgs: ['--password-store=basic', '--use-mock-keychain'],
  });
  const cookies = (await src.cookies()).filter((c) => /(^|\.)google\.[a-z.]+$/.test(c.domain));
  await src.close();
  const sid = cookies.find((c) => c.name === 'SID');
  if (!sid || !sid.value) throw new Error(`No decryptable Google SID cookie found in Brave ${SRC_PROFILE} profile`);

  if (existsSync(PROFILE)) rmSync(PROFILE, { recursive: true });
  const dst = await chromium.launchPersistentContext(PROFILE, humanLaunch);
  await dst.addCookies(cookies);
  const page = await dst.newPage();
  await page.goto('https://myaccount.google.com/', { waitUntil: 'domcontentloaded' });
  const landed = page.url();
  console.log(`seeded ${cookies.length} cookies; myaccount landed on ${landed}`);
  if (new URL(landed).hostname !== 'myaccount.google.com') throw new Error('everyday Brave is not signed in to Google either');
  await dst.close();
} finally {
  rmSync(tmp, { recursive: true, force: true });
}
