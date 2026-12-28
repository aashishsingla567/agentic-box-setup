// Interactive setup for tailnet-renew on macOS or Linux.
// Writes non-secret config to ~/.config/devbox/tailnet.env (mode 600),
// optional Google credentials to TAILNET_CREDS_DIR (mode 600),
// and installs/reloads the macOS LaunchAgent or Linux systemd user timer.
import { execFileSync } from 'node:child_process';
import { chmodSync, mkdirSync, writeFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { dirname, join } from 'node:path';
import { createInterface } from 'node:readline';
import { MAC } from './browser.ts';
import { checkBunVersion, defaultConfigFile, defaultCredsDir, loadTailnetEnv } from './env.ts';
import { decodeBase32 } from './google-login.ts';

const DIR = import.meta.dirname;
const DEFAULT_LABEL = 'dev.agentic-box.tailnet-renew';

function hasFlag(flag: string): boolean {
  return process.argv.includes(flag);
}

function writeSecretFile(path: string, content: string): void {
  mkdirSync(dirname(path), { recursive: true, mode: 0o700 });
  writeFileSync(path, content, { mode: 0o600 });
  chmodSync(path, 0o600);
}

async function promptLine(label: string, defaultValue = ''): Promise<string> {
  const suffix = defaultValue ? ` [${defaultValue}]` : '';
  process.stdout.write(`${label}${suffix}: `);
  const rl = createInterface({ input: process.stdin, output: process.stdout });
  const answer = await new Promise<string>((resolve) => {
    rl.once('line', (line) => {
      rl.close();
      resolve(line.trim());
    });
  });
  return answer || defaultValue;
}

async function promptHidden(label: string): Promise<string> {
  if (!process.stdin.isTTY) {
    return promptLine(label);
  }
  process.stdout.write(`${label}: `);
  return new Promise<string>((resolve) => {
    let value = '';
    const stdin = process.stdin;
    const wasRaw = stdin.isRaw;
    stdin.setRawMode(true);
    stdin.resume();
    stdin.setEncoding('utf8');

    const cleanup = (): void => {
      stdin.off('data', onData);
      stdin.setRawMode(wasRaw);
      stdin.pause();
      process.stdout.write('\n');
    };

    const onData = (chunk: string): void => {
      for (const ch of chunk) {
        if (ch === '\r' || ch === '\n') {
          cleanup();
          resolve(value);
          return;
        }
        if (ch === '\u0003') {
          cleanup();
          process.exit(130);
        }
        if (ch === '\u007f' || ch === '\b') {
          if (value.length > 0) value = value.slice(0, -1);
          continue;
        }
        value += ch;
      }
    };

    stdin.on('data', onData);
  });
}

function escapeXml(value: string): string {
  return value
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&apos;');
}

function installMacLaunchAgent(label: string): string {
  const plistPath = join(homedir(), 'Library/LaunchAgents', `${label}.plist`);
  const bunPath = process.execPath;
  const renewPath = join(DIR, 'renew.ts');
  const outLog = join(DIR, 'launchd.log');

  const plist = `<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${escapeXml(label)}</string>
  <key>ProgramArguments</key>
  <array>
    <string>${escapeXml(bunPath)}</string>
    <string>${escapeXml(renewPath)}</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${escapeXml(DIR)}</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>StartInterval</key>
  <integer>10800</integer>
  <key>RunAtLoad</key>
  <true/>
  <key>ProcessType</key>
  <string>Background</string>
  <key>StandardOutPath</key>
  <string>${escapeXml(outLog)}</string>
  <key>StandardErrorPath</key>
  <string>${escapeXml(outLog)}</string>
</dict>
</plist>
`;
  mkdirSync(dirname(plistPath), { recursive: true });
  writeFileSync(plistPath, plist);
  execFileSync('plutil', ['-lint', plistPath], { stdio: 'inherit' });

  const uid = process.getuid?.();
  if (uid !== undefined) {
    const domain = `gui/${uid}`;
    try {
      execFileSync('launchctl', ['bootout', `${domain}/${label}`], { stdio: 'ignore' });
    } catch {}
    execFileSync('launchctl', ['bootstrap', domain, plistPath], { stdio: 'inherit' });
  }
  return plistPath;
}

function installLinuxSystemd(): string {
  const unitDir = join(homedir(), '.config/systemd/user');
  const servicePath = join(unitDir, 'tailnet-renew.service');
  const timerPath = join(unitDir, 'tailnet-renew.timer');
  const bunPath = process.execPath;
  const renewPath = join(DIR, 'renew.ts');

  const service = `[Unit]
Description=Renew Tailscale/Headscale OIDC auth

[Service]
Type=oneshot
WorkingDirectory=${DIR}
ExecStart=${bunPath} ${renewPath}
`;
  const timer = `[Unit]
Description=Run tailnet-renew every 3 hours

[Timer]
OnBootSec=2min
OnUnitActiveSec=3h
Persistent=true

[Install]
WantedBy=timers.target
`;
  mkdirSync(unitDir, { recursive: true });
  writeFileSync(servicePath, service);
  writeFileSync(timerPath, timer);
  execFileSync('systemctl', ['--user', 'daemon-reload'], { stdio: 'inherit' });
  execFileSync('systemctl', ['--user', 'enable', '--now', 'tailnet-renew.timer'], { stdio: 'inherit' });
  return timerPath;
}

const bunCheck = checkBunVersion();
if (!bunCheck.ok) {
  console.error(`ERROR: ${bunCheck.message}`);
  console.error('Install or select Bun 1.4.3+ (e.g. `mise use bun@1.4.5`) and re-run `bun run setup`.');
  process.exit(1);
}

const existing = loadTailnetEnv();
const account = await promptLine('Google account email for Tailnet OIDC', existing.TAILNET_ACCOUNT ?? '');
if (!account || !account.includes('@')) {
  console.error('ERROR: A valid email address is required.');
  process.exit(1);
}
const renewHours = await promptLine('Renew when fewer than N hours remain', existing.TAILNET_RENEW_WITHIN_HOURS ?? '30');
const braveProfile = await promptLine('Everyday Brave profile name (for seed.ts)', existing.BRAVE_PROFILE ?? 'Default');
const credsDir = existing.TAILNET_CREDS_DIR ?? defaultCredsDir();
const launchdLabel = existing.TAILNET_LAUNCHD_LABEL ?? DEFAULT_LABEL;

const configLines = [
  `TAILNET_ACCOUNT=${account}`,
  `TAILNET_RENEW_WITHIN_HOURS=${renewHours}`,
  `BRAVE_PROFILE=${braveProfile}`,
  `TAILNET_CREDS_DIR=${credsDir}`,
];
if (existing.TAILNET_LOGIN_SERVER) configLines.push(`TAILNET_LOGIN_SERVER=${existing.TAILNET_LOGIN_SERVER}`);
if (existing.BRAVE_BIN) configLines.push(`BRAVE_BIN=${existing.BRAVE_BIN}`);
if (existing.BRAVE_USER_DATA) configLines.push(`BRAVE_USER_DATA=${existing.BRAVE_USER_DATA}`);
if (existing.TAILSCALE_BIN) configLines.push(`TAILSCALE_BIN=${existing.TAILSCALE_BIN}`);
if (MAC) configLines.push(`TAILNET_LAUNCHD_LABEL=${launchdLabel}`);

const configFile = defaultConfigFile();
writeSecretFile(configFile, configLines.join('\n') + '\n');
console.log(`Wrote config: ${configFile} (mode 600)`);

if (!hasFlag('--skip-creds')) {
  console.log('\nOptional: store Google password + TOTP setup key for unattended re-login (mode 600).');
  console.log('Leave blank to skip and use `bun run seed` from Brave instead.');
  const password = await promptHidden('Google password (hidden)');
  if (password) {
    const rawTotp = await promptHidden('Google Authenticator base32 TOTP secret (hidden)');
    if (rawTotp) {
      decodeBase32(rawTotp);
      writeSecretFile(join(credsDir, 'password'), password + '\n');
      writeSecretFile(join(credsDir, 'totp-secret'), rawTotp.trim() + '\n');
      console.log(`Wrote credentials in ${credsDir} (mode 600)`);
    } else {
      console.log('Skipped writing credentials (both password and TOTP secret are required).');
    }
  } else {
    console.log('Skipped writing credentials.');
  }
}

if (!hasFlag('--skip-service')) {
  if (MAC) {
    const plistPath = installMacLaunchAgent(launchdLabel);
    console.log(`Installed and loaded LaunchAgent: ${plistPath}`);
  } else {
    const timerPath = installLinuxSystemd();
    console.log(`Installed and enabled systemd timer: ${timerPath}`);
  }
}

console.log('\nDone! Next steps:');
console.log('  1. Sign into your Google account in Brave, then run: bun run seed');
console.log('  2. Check status anytime with: bun run renew');
