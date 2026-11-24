# pstack multi-provider setup

Opt-in provisioning package for `pstack` / Poteto Mode across T3 Code (Claude Code, Codex, managed Antigravity profiles), standalone OpenCode, Cursor, and standalone Antigravity CLI (`agy`).

`pstack` is omitted from `defaults.json`'s default `packages` list so default machine plans stay unchanged. Select it explicitly with `--only`:

```bash
./install.sh --only pstack --plan
./install.sh --only pstack --apply
./install.sh --only pstack --stage verify
```

Or add `"pstack"` to `packages` in a host `*.local.json` file.

## Components

| Component | What it manages |
| --- | --- |
| `pstack.t3` | Removes conflicting `pstack@cursor-plugins` if present, runs `chhoumann/t3-pstack install` (Claude Code, Codex, all T3 Antigravity profiles, and Kiro if configured), and writes `~/.config/t3-pstack/models.md`. |
| `pstack.t3-ux` | Sets `showSkillsInSlashMenu: true` in `~/.t3/userdata/client-settings.json` and adds `CLAUDE_CODE_ENABLE_TODO_TOOLS=1` to `providerInstances.claudeAgent.environment` in `~/.t3/userdata/settings.json` (preserving secrets and unrelated keys). |
| `pstack.opencode` | Installs `devalade/pstack-opencode` into isolated `~/.config/opencode/{skills,agents,commands}` (never touching `~/.agents/skills`) and rewrites `opencode2` -> `opencode` and `~/.agents/skills` -> `~/.config/opencode/skills`. |
| `pstack.cursor` | Installs upstream `cursor/plugins/pstack` (+ missing `cursor-team-kit/skills`) into `~/.cursor/plugins/local/pstack`. |
| `pstack.antigravity-cli` | Installs standalone `pstack` (+ missing `cursor-team-kit/skills`) into `~/.gemini/config/plugins/pstack` with `.antigravity-plugin/plugin.json`, no T3-only `hooks.json`, and stripped Cursor-only model slug in `poteto-agent.md` so `agy plugin validate` passes cleanly. |

## Isolation and Preservation

- **Existing `~/.config/t3-pstack/models.md`:** Preserved unless `pstack.overwrite_models` is set to `true`.
- **Symlinked T3 configs:** Writes follow resolved paths atomically without replacing symlinks or clobbering `settings.json` secrets.
- **OpenCode vs shared skills:** Installing under `~/.config/opencode/` keeps 72+ pstack skills out of `~/.agents/skills`, avoiding duplication across Codex, Claude Code, and Antigravity.
