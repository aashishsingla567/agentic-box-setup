# Validation record

Configurable provisioning extension, checked on the existing Linux Mint devbox on 2026-10-27:

- 28 configuration/adapter tests: precedence and types, OS/architecture checks, read-only plans, stage ordering, component selection, one startup transaction, fail-fast dispatch, unmanaged-file preservation, archive traversal refusal, runtime service-start policy, CLI-only desktop exclusion, tailnet identity preservation, private auth-key transport, disabling cleanup before enabling overdue timers, degraded status handling, fresh OpenCode PATH, exact Node minimum versions, preservation of unknown proxy credentials, malformed model responses and credential redirect prevention.
- 30 startup tests: original eCryptfs identity/guard/health/rollback coverage, UUID-backed mount identity including homes on root, wrong/nested mount refusal, configured ports, partial setup without application prerequisites, original backup retention across successive scopes, failure rollback without restoring an already-disabled auto-unmount marker, and monitor reload after a failed upgrade rolls code/config back.
- Isolated integration with the real setuid eCryptfs helper: locked writes denied, interactive-helper mount succeeds with a disposable keyring/UID, relock exposes the read-only layer, legacy data remains unchanged. Only temporary test data and a private mount/passwd namespace are used.
- All Python files compile, every shell script passes `bash -n`, root systemd units pass `systemd-analyze verify`, local documentation links resolve, and staged diffs pass whitespace checks.
- Pinned x86_64 proxy release downloaded to a disposable directory: upstream SHA-256 digest and archive binary path checked; no binary installed.

Commands:

```bash
uv run pytest
uv run pyright
while IFS= read -r script; do bash -n "$script" || exit; done < <(git ls-files '*.sh')
sudo systemd-analyze verify assets/systemd/agentic-home-guard@.service assets/systemd/agentic-startup@.service
sudo unshare --mount --propagation private /usr/bin/python3 tests/mount_namespace.py
```

CI runs non-privileged fixtures/plans on Python 3.10 and 3.12. The privileged integration requires eCryptfs support, ecryptfs-utils, keyutils and util-linux; it is not a CI result.

This extension was not applied to the live machine. Its previously installed startup stack still reported verified unlocked home, functional proxy/T3, online tailnet and connected tunnel edge during the read-only check. The external authenticated UI remains unverified. Existing uncommitted runtime work was kept in its original checkout.

On 2026-10-27 the user confirmed that the second MacBook SSH command using the existing key succeeded. A subsequent read-only check confirmed valid sshd configuration, the root-owned authorization file ahead of home-based keys, enabled/active SSH and startup services, and healthy local applications/tunnel edge. This connection was made while home was already unlocked; pre-login or locked-home access remains a separate boot test.

Not measured: a fresh OS install, aarch64 hardware deployment, OS-encrypted LUKS boot, a public-key connection from a second device before desktop login, logout persistence across a real remote session, or a controlled reboot. The three-minute SSH and five-minute post-unlock readiness targets require those acceptance measurements. No partitioning, OS replacement, TPM enrollment, key migration, remote identity reset or reboot was performed.

## 2027-01-01 Follow-up Validation

Checked on the live Linux Mint 21.3 devbox (`6.8.0-124-generic`, `6.8.0-163-generic` staged for reboot) after plain ext4 switch, Wave 1 cleanup, and `t3os`-inspired ports:

- Unit tests: `python3 -m unittest discover -s tests -q` (run after Wave 2 edits; covers `429` smoke-test handling, `gsettings reset`, `wait_idle()` missing-`ss` guard, `startup_install.py` redacted error formatting, and `devbox doctor` extra checks).
- Shell syntax: `bash -n` on `migration/t3os-backup.sh`, `migration/t3os-restore.sh`, `assets/tools/common.sh`, and `assets/tools/t3code.sh`.
- Live machine checks: HTTPS apt mirrors (`ftp.iitm.ac.in`, `security.ubuntu.com`) returned HTTP `200` and passed `apt-get update`; `env -i` verified `zsh -c`, `zsh -lc`, `zsh -ic`, and `bash -ic` resolve agent CLIs (`uv`, `delta`, `fd`, `rg`, `just`, `bun`); `0` failed system/user units.
- Still unmeasured: reboot into `6.8.0-163-generic`, `systemd-tmpfiles-setup.service` timing after reboot, and `t3os-restore.sh` end-to-end run against a disposable target.
