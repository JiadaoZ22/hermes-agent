# `deploy/vibecoderdhs/` — optional, reproducible deployment bundle

Everything needed to recreate an **exact copy** of the isolated `vibecoderdhs`
Hermes Agent gateway on another machine. The application code, approval fence and
clock guard live in the repository proper; this folder adds the **machine-level
wiring** that is normally created by hand and never tracked:

* the launcher wrapper (pinned `HERMES_HOME`, isolated venv, workspace env, clock guard);
* the workspace single-source-of-truth environment file;
* the **23 workspace symlinks** that redirect knowledge/output/cache trees off the ext4
  control home onto the (optionally large/NTFS) data workspace (`home/symlinks.list`);
* the systemd **user** service and its stay-alive drop-in;
* a sanitized `config.yaml` (models, smart-fence policy, approval window);
* a **secret-free** `.env` scaffold.

Nothing here is required to run the test suite or import the package — it is
strictly an opt-in deployment aid. `install.sh` renders the templates and writes
the live files, but never starts or restarts a service.

## Why this is separate from the code

The built-in hard fence (privilege escalation, deletion, host/agent shutdown,
network disconnection always reach a human) is implemented in
[`tools/approval_detection.py`](../../tools/approval_detection.py)
(`SMART_MANUAL_ONLY_*` / `is_smart_manual_only`) and
[`tools/approval.py`](../../tools/approval.py), and covered by
[`tests/tools/test_approval_smart_manual_fence.py`](../../tests/tools/test_approval_smart_manual_fence.py).
The boot clock-settle guard is
[`scripts/wait-clock-settled.sh`](../../scripts/wait-clock-settled.sh) with its
own regression test. Those travel with the code automatically. This directory only
captures how those pieces are **wired onto a specific host**.

## Layout and where each file lands

| Template (this folder) | Installed location (after rendering) |
|---|---|
| `bin/vibecoderdhs.tmpl` | `~/.local/bin/vibecoderdhs` (mode 755) |
| `home/workspace-vibecoderdhs.env.tmpl` | `$AGENT_HOME/workspace-vibecoderdhs.env` |
| `home/symlinks.list` | drives 23 symlinks `$AGENT_HOME/<name>` → `$WORKSPACE_ROOT/vibecoderdhs-<name>` |
| `home/env.example.tmpl` | `$AGENT_HOME/.env` (mode 600, **never overwritten**) |
| `home/config.yaml.tmpl` | `$AGENT_HOME/config.yaml` (mode 600) |
| `systemd/vibecoderdhs-gateway.service.tmpl` | `~/.config/systemd/user/vibecoderdhs-gateway.service` |
| `systemd/99-stayalive.conf.tmpl` | `~/.config/systemd/user/vibecoderdhs-gateway.service.d/99-stayalive.conf` |
| `install.sh` | not installed — the renderer/deployer |

`$AGENT_HOME` defaults to `~/.vibecoderdhs-home` and **must be on a real ext4/Linux
filesystem owned by the user**. A FUSE/NTFS data mount is forced to uid 0 and
cannot honor the `0600` permissions Hermes requires for secrets/state, so the
control home stays on ext4 while large knowledge/output/cache data is symlinked
out to the (optionally NTFS) workspace root.

`@@TOKEN@@` placeholders (`@@REPO_DIR@@`, `@@AGENT_HOME@@`, `@@WORKSPACE_ROOT@@`,
`@@VENV_PY@@`, `@@NPM_GLOBAL@@`, `@@HOME@@`, `@@AGENT_NAME@@`) are substituted by
the installer — no hand-editing of the installed files is needed.

## Encoded policy (mirrors the live build)

* **Approvals:** `mode: smart`, `timeout: 900` (15-minute human window).
* **Guardian mini-model:** `auxiliary.approval` → `doubao-seed-2.0-mini` on the
  `volcengine`/custom Ark endpoint. It may auto-approve routine work, removing the
  per-`execute_code` ticket burden during long runs.
* **Compression/compaction model:** `auxiliary.compression` and the other side
  tasks → `doubao-seed-2.1-lite`.
* **Hard fence in code, not just config:** sudo/doas, file/data deletion, service
  and host shutdown, agent/gateway self-termination, and network disconnection skip
  the guardian and always require a one-shot human approval. Hardline floors
  (recursive rm of roots, `mkfs`, `dd` to a block device, fork bomb, reboot) remain
  un-bypassable under every mode including YOLO.
* **Provenance plugin enabled by default:** the `deletion-fence` plugin (per-file
  "not created this turn" escalation) is turned on under `plugins.enabled`, matching
  the reference deployment; set it to `[]` to rely on the core hard fence alone.
* **Secrets via environment only:** every key is `${VOLCENGINE_API_KEY}` /
  `${FEISHU_*}`; the committed templates contain no credentials and the real
  `.env` is git-ignored.

## Reproduce on a new machine

```bash
# 0. Prereqs: Linux, bash, python 3.14 (uv recommended), systemd user manager,
#    an ext4 home, and a data disk for the workspace (filesystem type arbitrary).
git clone <fork-url> hermes-agent && cd hermes-agent
git checkout Hermes-0.23.3

# 1. Build the isolated venv and console script.
uv venv && uv pip install -e .

# 2. Preview the deployment (no changes). --workspace is optional (defaults to
#    ~/vibecoderdhs-workspace); point it at a large data disk when available.
./deploy/vibecoderdhs/install.sh --dry-run \
    --repo "$PWD" \
    --home "$HOME/.vibecoderdhs-home" \
    --workspace /mnt/data/vibecoderdhs-workspace

# 3. Apply (existing files are kept unless --force is given).
./deploy/vibecoderdhs/install.sh \
    --repo "$PWD" \
    --workspace /mnt/data/vibecoderdhs-workspace

# 4. Fill in secrets, then enable the service.
$EDITOR "$HOME/.vibecoderdhs-home/.env"
systemctl --user daemon-reload
systemctl --user enable --now vibecoderdhs-gateway
loginctl enable-linger "$USER"      # survive logout / reboot
```

### Safety properties of the installer

* Idempotent: re-running skips files that already exist unless `--force`.
* Workspace symlinks are reconciled from `home/symlinks.list`: correct symlinks are
  kept, missing ones created, and a real directory/file or a mismatched symlink is
  never replaced (a warning asks for manual review).
* The real `.env` is never clobbered (the scaffold is only written when absent,
  or with an explicit `--force`). The encrypted `vault/` is never written by the
  installer — restore it out-of-band or re-pair logins on the new host.
* Refuses to run when the venv or clock guard is missing, and verifies the control
  home is owned by the current user.
* Validates the rendered `config.yaml` parses as YAML.
* Never calls `systemctl start/restart/stop` — service lifecycle stays manual.
* `--dry-run` prints every action without writing.

## Relocating the workspace later

Edit `JD_WORKSPACE_ROOT` in `$AGENT_HOME/workspace-vibecoderdhs.env`, then re-run
`install.sh --workspace <new-root>`. The symlink step reconciles every entry in
`home/symlinks.list` against the new root (existing correct links are kept; a
mismatched link or a real directory is warned about, never auto-replaced), and the
env/config templates are re-rendered (add `--force` to replace an already-rendered
config). The launcher reads only that one env file, so no other path needs editing.
