// Shared env/config loader for tailnet-renew.
// Reads ~/.config/tailnet-renew.env (legacy) and ~/.config/devbox/tailnet.env,
// letting explicit process.env values take precedence.
import { existsSync, readFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { join } from 'node:path';

export const ALLOWED_ENV_KEYS = [
  'TAILNET_ACCOUNT',
  'TAILNET_LOGIN_SERVER',
  'TAILNET_RENEW_WITHIN_HOURS',
  'TAILNET_CREDS_DIR',
  'TAILNET_LAUNCHD_LABEL',
  'BRAVE_BIN',
  'BRAVE_PROFILE',
  'BRAVE_USER_DATA',
  'TAILSCALE_BIN',
] as const;

export type EnvKey = (typeof ALLOWED_ENV_KEYS)[number];

const ALLOWED_SET = new Set<string>(ALLOWED_ENV_KEYS);

export function defaultConfigFile(): string {
  return join(homedir(), '.config/devbox/tailnet.env');
}

export function defaultCredsDir(): string {
  return join(homedir(), '.config/tailnet-renew');
}

export function parseEnvContent(content: string): Partial<Record<EnvKey, string>> {
  const out: Partial<Record<EnvKey, string>> = {};
  for (const rawLine of content.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith('#')) continue;
    const eq = line.indexOf('=');
    if (eq <= 0) continue;
    const key = line.slice(0, eq).trim();
    if (!ALLOWED_SET.has(key)) continue;
    let value = line.slice(eq + 1).trim();
    if (
      (value.startsWith('"') && value.endsWith('"') && value.length >= 2) ||
      (value.startsWith("'") && value.endsWith("'") && value.length >= 2)
    ) {
      value = value.slice(1, -1);
    }
    out[key as EnvKey] = value;
  }
  return out;
}

export function loadTailnetEnv(): Partial<Record<EnvKey, string>> {
  const merged: Partial<Record<EnvKey, string>> = {};
  for (const file of [join(homedir(), '.config/tailnet-renew.env'), defaultConfigFile()]) {
    if (!existsSync(file)) continue;
    Object.assign(merged, parseEnvContent(readFileSync(file, 'utf8')));
  }
  for (const key of ALLOWED_ENV_KEYS) {
    const fromEnv = process.env[key];
    if (fromEnv !== undefined && fromEnv !== '') {
      merged[key] = fromEnv;
    }
  }
  return merged;
}

export function checkBunVersion(version = Bun.version): { ok: boolean; message?: string } {
  const parts = version.split('.').map((p) => Number.parseInt(p, 10));
  const major = parts[0] ?? 0;
  const minor = parts[1] ?? 0;
  const patch = parts[2] ?? 0;
  // Bun < 1.4.3 emits 'response' instead of 'upgrade' for HTTP 101 in node:http.request,
  // which hangs playwright-core's bundled ws client in connectOverCDP.
  const ok = major > 1 || (major === 1 && (minor > 4 || (minor === 4 && patch >= 3)));
  if (ok) return { ok: true };
  return {
    ok: false,
    message: `Bun ${version} has a node:http 101 upgrade bug that hangs playwright-core connectOverCDP; use Bun 1.4.3+.`,
  };
}
