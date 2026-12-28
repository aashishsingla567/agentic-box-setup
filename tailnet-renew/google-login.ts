// Fresh Google sign-in for when Google has signed the automation profile out.
// Reads the account password and authenticator-app (TOTP) setup key from
// TAILNET_CREDS_DIR (default ~/.config/tailnet-renew/{password,totp-secret}, mode 600).
// Without them the caller falls back to re-seeding from everyday Brave.
import { createHmac } from 'node:crypto';
import { existsSync, readFileSync, statSync } from 'node:fs';
import { join } from 'node:path';
import type { Locator, Page } from 'playwright-core';
import { defaultCredsDir } from './env.ts';

export interface Credentials {
  readonly password: string;
  readonly totpSecret: string;
}

export type SignInStep =
  | 'email'
  | 'password'
  | 'authenticator code'
  | 'choose authenticator'
  | 'phone prompt'
  | 'try another way';

export function loadCredentials(credsDir = process.env.TAILNET_CREDS_DIR ?? defaultCredsDir()): Credentials | null {
  const pw = join(credsDir, 'password');
  const totpFile = join(credsDir, 'totp-secret');
  if (!existsSync(pw) || !existsSync(totpFile)) return null;
  for (const f of [pw, totpFile]) {
    if (statSync(f).mode & 0o077) throw new Error(`${f} must be mode 600`);
  }
  return {
    password: readFileSync(pw, 'utf8').replace(/\r?\n$/, ''),
    totpSecret: readFileSync(totpFile, 'utf8').trim(),
  };
}

export function decodeBase32(s: string): Buffer {
  const alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567';
  let bits = '';
  for (const c of s.toUpperCase().replace(/[\s=-]/g, '')) {
    const v = alphabet.indexOf(c);
    if (v < 0) throw new Error('TOTP setup key is not valid base32');
    bits += v.toString(2).padStart(5, '0');
  }
  const bytes = bits.match(/.{8}/g) ?? [];
  return Buffer.from(bytes.map((b) => parseInt(b, 2)));
}

// RFC 6238, as used by Google Authenticator: SHA-1, 30s step, 6 digits.
export function totp(secret: string, now = Date.now()): string {
  const counter = Buffer.alloc(8);
  counter.writeBigUInt64BE(BigInt(Math.floor(now / 30_000)));
  const h = createHmac('sha1', decodeBase32(secret)).update(counter).digest();
  const last = h[h.length - 1];
  if (last === undefined) throw new Error('HMAC-SHA1 digest was empty');
  const o = last & 0xf;
  return String((h.readUInt32BE(o) & 0x7fffffff) % 1_000_000).padStart(6, '0');
}

// Handles one Google sign-in step on `page`, if it is one. Returns a label for
// the step it handled, or null if the page isn't a sign-in step.
export async function signInStep(
  page: Page,
  account: string,
  creds: Credentials,
  onPhonePrompt?: () => void,
): Promise<SignInStep | null> {
  // Google keeps hidden decoy inputs (e.g. hiddenPassword) next to the real ones.
  const find = (sel: string): Locator => page.locator(sel).filter({ visible: true }).first();
  const visible = (l: Locator): Promise<boolean> => l.isVisible().catch(() => false);

  if (await visible(find('input[name=ca]'))) {
    throw new Error('Google is showing a captcha; sign in once by hand from this machine');
  }
  // Submit with Enter: Google's Next buttons sit under a transition overlay
  // that swallows clicks. Then wait for the field to go, so the next pass sees
  // the following step rather than this one again.
  const submit = async (input: Locator): Promise<void> => {
    await input.press('Enter');
    await input.waitFor({ state: 'hidden', timeout: 20_000 }).catch(() => {});
  };
  const email = find('input[name=identifier], input[type=email]');
  if (await visible(email)) {
    await email.fill(account);
    await submit(email);
    return 'email';
  }
  const password = find('input[name=Passwd], input[type=password]');
  if (await visible(password)) {
    await password.fill(creds.password);
    await submit(password);
    return 'password';
  }
  const code = find('input[name=totpPin], #totpPin');
  if (await visible(code)) {
    // Don't submit a code that expires mid-request.
    if (Date.now() % 30_000 > 25_000) await page.waitForTimeout(30_000 - (Date.now() % 30_000) + 500);
    await code.fill(totp(creds.totpSecret));
    await submit(code);
    return 'authenticator code';
  }
  // "Choose how you want to sign in": pick the authenticator app.
  const app = page.getByText(/Google Authenticator|authenticator app/i).filter({ visible: true }).first();
  if (await visible(app)) {
    await app.click();
    return 'choose authenticator';
  }
  // Phone prompt: wait for the user to tap Yes. "Don't ask again on this
  // device" is ticked by default, so one approval trusts this profile and later
  // sign-ins need only the password.
  const prompt = page
    .getByText(/Tap Yes on the notification|Google sent a notification/i)
    .filter({ visible: true })
    .first();
  if (await visible(prompt)) {
    const trust = page.getByRole('checkbox', { name: /Don.t ask again/i });
    if ((await visible(trust)) && !(await trust.isChecked().catch(() => true))) await trust.check().catch(() => {});
    onPhonePrompt?.();
    await prompt.waitFor({ state: 'hidden', timeout: 150_000 }).catch(() => {});
    return 'phone prompt';
  }
  // Other challenge pages: switch to another method.
  const another = page.getByText(/^Try another way$/i).filter({ visible: true }).first();
  if (await visible(another)) {
    await another.click();
    return 'try another way';
  }
  return null;
}
