#!/usr/bin/env bash
# ============================================================================
# install.sh — deploy the optional vibecoderdhs isolated-agent bundle.
# ============================================================================
# Renders the @@TOKEN@@ templates in this directory into a live machine layout:
#   ~/.local/bin/vibecoderdhs                 launcher wrapper
#   $AGENT_HOME/workspace-vibecoderdhs.env    workspace path single source of truth
#   $AGENT_HOME/.env                          secrets (from env.example, never overwritten)
#   $AGENT_HOME/config.yaml                   policy/model/fence config
#   ~/.config/systemd/user/vibecoderdhs-gateway.service(.d/99-stayalive.conf)
#
# Safe by default: never overwrites an existing file unless --force is passed;
# --dry-run prints every action without changing anything. Does NOT start or
# restart the gateway (run the systemctl commands yourself once secrets are set).
#
# Usage:
#   ./install.sh [--repo DIR] [--home DIR] [--workspace DIR] [--force] [--dry-run]
#
# Defaults assume this script lives at <REPO>/deploy/vibecoderdhs/install.sh.
# ============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"
AGENT_NAME="vibecoderdhs"

# --- Overridable locations ---------------------------------------------------
# Defaults are portable and assume nothing about disk layout. Point --workspace
# at a large (optionally non-ext4) data disk when you want knowledge/output/cache
# redirected there; the control home stays on the ext4 $HOME regardless.
AGENT_HOME="$HOME/.${AGENT_NAME}-home"
WORKSPACE_ROOT="$HOME/${AGENT_NAME}-workspace"
NPM_GLOBAL="$HOME/.npm-global/bin"
FORCE=0
DRY_RUN=0

while [ $# -gt 0 ]; do
  case "$1" in
    --repo)      REPO_DIR="$2"; shift 2;;
    --home)      AGENT_HOME="$2"; shift 2;;
    --workspace) WORKSPACE_ROOT="$2"; shift 2;;
    --force)     FORCE=1; shift;;
    --dry-run)   DRY_RUN=1; shift;;
    -h|--help)   grep '^#' "$0" | sed 's/^# \{0,1\}//'; exit 0;;
    *) echo "unknown argument: $1" >&2; exit 2;;
  esac
done

VENV_PY="$REPO_DIR/.venv/bin/python"
BIN_DIR="$HOME/.local/bin"
SYSTEMD_USER_DIR="$HOME/.config/systemd/user"
UNIT="$SYSTEMD_USER_DIR/${AGENT_NAME}-gateway.service"
DROPIN_DIR="$UNIT.d"

# --- Preflight ---------------------------------------------------------------
if [ ! -f "$VENV_PY" ]; then
  echo "ERROR: venv python not found at $VENV_PY" >&2
  echo "       create it first, e.g. (cd \"$REPO_DIR\" && uv venv && uv pip install -e .)" >&2
  exit 1
fi
if [ ! -x "$REPO_DIR/scripts/wait-clock-settled.sh" ]; then
  echo "ERROR: clock guard missing at $REPO_DIR/scripts/wait-clock-settled.sh" >&2
  exit 1
fi

run() { if [ "$DRY_RUN" -eq 1 ]; then printf 'DRY-RUN: '; fi; echo "+ $*"; [ "$DRY_RUN" -eq 1 ] || "$@"; }
# install_file SRC TEMPLATE DEST MODE — render tokens, honor --force.
install_rendered() {
  local src="$1" dest="$2" mode="$3"
  if [ -e "$dest" ] && [ "$FORCE" -ne 1 ]; then
    echo "SKIP (exists, use --force to replace): $dest"
    return 0
  fi
  run mkdir -p "$(dirname "$dest")"
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "DRY-RUN: render $src -> $dest (mode $mode)"
    return 0
  fi
  sed \
    -e "s#@@REPO_DIR@@#$REPO_DIR#g" \
    -e "s#@@VENV_PY@@#$VENV_PY#g" \
    -e "s#@@AGENT_HOME@@#$AGENT_HOME#g" \
    -e "s#@@WORKSPACE_ROOT@@#$WORKSPACE_ROOT#g" \
    -e "s#@@NPM_GLOBAL@@#$NPM_GLOBAL#g" \
    -e "s#@@HOME@@#$HOME#g" \
    -e "s#@@AGENT_NAME@@#$AGENT_NAME#g" \
    "$src" > "$dest"
  chmod "$mode" "$dest"
  echo "WROTE $dest"
}

echo "==> ${AGENT_NAME} deploy"
echo "    repo      : $REPO_DIR"
echo "    agent home: $AGENT_HOME (must be ext4 / owned by $USER)"
echo "    workspace : $WORKSPACE_ROOT"
echo "    dry-run   : $DRY_RUN   force: $FORCE"

# The control home must be a real Linux fs the user owns (NTFS/FUSE is uid 0).
# Do NOT pre-create logs/ or cache/ here: both are symlinks provisioned below from
# symlinks.list, and a real directory created first would block the symlink (the
# installer then leaves it in place rather than replacing it).
run mkdir -p "$AGENT_HOME"
run mkdir -p "$WORKSPACE_ROOT" "$BIN_DIR" "$SYSTEMD_USER_DIR" "$DROPIN_DIR"
if [ "$DRY_RUN" -eq 0 ]; then
  owner_uid="$(stat -c '%u' "$AGENT_HOME")"
  if [ "$owner_uid" != "$(id -u)" ]; then
    echo "ERROR: $AGENT_HOME is owned by uid $owner_uid, not $(id -u). Use an ext4 path via --home." >&2
    exit 1
  fi
fi

# --- Workspace symlinks -------------------------------------------------------
# Redirect every knowledge/output/cache tree out of the ext4 control home into the
# (optionally large/NTFS) workspace. The dir-name manifest is home/symlinks.list;
# each <name> becomes $AGENT_HOME/<name> -> $WORKSPACE_ROOT/<agent>-<name>.
# Idempotent: existing correct symlinks are left alone; a real dir/file is never
# replaced (warn for manual review). --force does NOT override that safety.
SYMLINK_MANIFEST="$SCRIPT_DIR/home/symlinks.list"
if [ -f "$SYMLINK_MANIFEST" ]; then
  echo "==> provisioning workspace symlinks"
  while IFS= read -r link_name || [ -n "$link_name" ]; do
    [ -z "$link_name" ] && continue
    case "$link_name" in \#*) continue ;; esac
    link_path="$AGENT_HOME/$link_name"
    target_path="$WORKSPACE_ROOT/${AGENT_NAME}-$link_name"
    run mkdir -p "$target_path"
    if [ -L "$link_path" ]; then
      current="$(readlink "$link_path")"
      if [ "$current" = "$target_path" ]; then
        echo "KEEP symlink $link_path -> $target_path"
      else
        echo "WARN symlink $link_path points at '$current' (want '$target_path'); leaving untouched"
      fi
    elif [ -e "$link_path" ]; then
      echo "WARN $link_path exists and is not a symlink; leaving untouched (manual review)"
    else
      run ln -s "$target_path" "$link_path"
    fi
  done < "$SYMLINK_MANIFEST"
  # The config's extra skills root is not in the generic manifest (different suffix).
  run mkdir -p "$WORKSPACE_ROOT/${AGENT_NAME}-skills-prod-unique"
else
  echo "WARN symlink manifest not found: $SYMLINK_MANIFEST (skipping)"
fi

# 1. Launcher wrapper.
install_rendered "$SCRIPT_DIR/bin/${AGENT_NAME}.tmpl" "$BIN_DIR/${AGENT_NAME}" 755

# 2. Workspace single-source-of-truth env.
install_rendered "$SCRIPT_DIR/home/workspace-${AGENT_NAME}.env.tmpl" \
  "$AGENT_HOME/workspace-${AGENT_NAME}.env" 644

# 3. Secrets scaffold — never clobber a real .env.
if [ ! -f "$AGENT_HOME/.env" ] || [ "$FORCE" -eq 1 ]; then
  install_rendered "$SCRIPT_DIR/home/env.example.tmpl" "$AGENT_HOME/.env" 600
  echo "NOTE: fill in secrets in $AGENT_HOME/.env before starting the gateway."
else
  echo "SKIP (secrets preserved): $AGENT_HOME/.env"
fi

# 4. Policy/model/fence config.
install_rendered "$SCRIPT_DIR/home/config.yaml.tmpl" "$AGENT_HOME/config.yaml" 600

# 5. systemd user unit + stay-alive drop-in.
install_rendered "$SCRIPT_DIR/systemd/${AGENT_NAME}-gateway.service.tmpl" "$UNIT" 644
install_rendered "$SCRIPT_DIR/systemd/99-stayalive.conf.tmpl" "$DROPIN_DIR/99-stayalive.conf" 644

if [ "$DRY_RUN" -eq 1 ]; then
  echo "Dry run complete — no changes made."
  exit 0
fi

# Validate the rendered config parses as YAML (anchors/aliases included). The build
# venv may not ship pyyaml, so try it first then fall back to a system interpreter.
YAML_PY=""
for cand in "$VENV_PY" "$(command -v python3)" /usr/bin/python3; do
  [ -n "$cand" ] && "$cand" -c 'import yaml' 2>/dev/null && { YAML_PY="$cand"; break; }
done
if [ -n "$YAML_PY" ]; then
  if "$YAML_PY" -c "import yaml; yaml.safe_load(open('$AGENT_HOME/config.yaml'))" 2>/dev/null; then
    echo "OK: config.yaml parses as YAML ($YAML_PY)."
  else
    echo "ERROR: rendered config.yaml failed YAML parse — check the template." >&2
    exit 1
  fi
else
  echo "WARN: no interpreter with pyyaml found; skipped config YAML validation." >&2
fi

cat <<EOF

Deploy complete. Next steps (run manually):
  1. Edit secrets:        $AGENT_HOME/.env
  2. Reload user units:   systemctl --user daemon-reload
  3. Enable + start:      systemctl --user enable --now ${AGENT_NAME}-gateway
  4. Status / logs:       systemctl --user status ${AGENT_NAME}-gateway
                          tail -f $AGENT_HOME/logs/gateway.log
  5. Linger across reboot: loginctl enable-linger "$USER"
Smoke test the wrapper without a gateway:  ${AGENT_NAME} --version
EOF
