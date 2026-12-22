#!/usr/bin/env bash
# Non-destructive installer for GitBridge.
# Default is a dry run; pass --apply to change the system.
# It never starts, enables or restarts services and never overwrites the config.
set -euo pipefail

PREFIX="/opt/gitbridge"
UNIT_DIR="/etc/systemd/system"
CONFIG_DIR="/etc/gitbridge"
SERVICE_USER="gitbridge"
APPLY=0
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"

usage() {
  cat <<'EOF'
usage: install.sh [--apply] [--prefix DIR] [--unit-dir DIR] [--config-dir DIR] [--user NAME]

  --apply         perform the changes (default: dry run, prints only)
  --prefix DIR    install prefix (default: /opt/gitbridge)
  --unit-dir DIR  systemd unit directory (default: /etc/systemd/system)
  --config-dir DIR configuration directory (default: /etc/gitbridge)
  --user NAME     service user (default: gitbridge)
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --apply) APPLY=1; shift ;;
    --dry-run) APPLY=0; shift ;;
    --prefix) PREFIX="$2"; shift 2 ;;
    --unit-dir) UNIT_DIR="$2"; shift 2 ;;
    --config-dir) CONFIG_DIR="$2"; shift 2 ;;
    --user) SERVICE_USER="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

run() {
  if [[ "$APPLY" -eq 1 ]]; then
    echo "+ $*"
    "$@"
  else
    echo "[dry-run] $*"
  fi
}

echo "GitBridge installer (mode: $([[ $APPLY -eq 1 ]] && echo APPLY || echo DRY-RUN))"
echo "  project:    $PROJECT_DIR"
echo "  prefix:     $PREFIX"
echo "  unit dir:   $UNIT_DIR"
echo "  config dir: $CONFIG_DIR"
echo "  user:       $SERVICE_USER"
echo

command -v python3 >/dev/null || { echo "python3 is required" >&2; exit 1; }
command -v git >/dev/null || { echo "git is required" >&2; exit 1; }
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' \
  || { echo "Python >= 3.11 is required" >&2; exit 1; }

if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
  run useradd --system --home-dir /var/lib/gitbridge --shell /usr/sbin/nologin "$SERVICE_USER"
else
  echo "[skip] user $SERVICE_USER already exists"
fi

run install -d -m 0755 "$PREFIX"
run install -d -m 0755 "$CONFIG_DIR"
run install -d -m 0750 -o root -g "$SERVICE_USER" "$CONFIG_DIR/secrets"
run install -d -m 0700 -o "$SERVICE_USER" -g "$SERVICE_USER" /var/lib/gitbridge

# Code: copy the package next to its docs; never remove unrelated files.
run install -d -m 0755 "$PREFIX/gitbridge"
for file in "$PROJECT_DIR"/gitbridge/*.py; do
  run install -m 0644 "$file" "$PREFIX/gitbridge/"
done
run install -d -m 0755 "$PREFIX/docs/en" "$PREFIX/docs/es"
for file in "$PROJECT_DIR"/docs/e[ns]/*.md; do
  run install -m 0644 "$file" "$PREFIX/docs/$(basename "$(dirname "$file")")/"
done
run install -m 0644 "$PROJECT_DIR/README.md" "$PREFIX/README.md"
run install -m 0644 "$PROJECT_DIR/config.example.toml" "$PREFIX/config.example.toml"

WRAPPER="$(mktemp)"
cat > "$WRAPPER" <<EOF
#!/bin/sh
set -eu
PYTHONPATH="$PREFIX\${PYTHONPATH:+:\$PYTHONPATH}" exec python3 -m gitbridge "\$@"
EOF
chmod 0755 "$WRAPPER"
run install -m 0755 "$WRAPPER" /usr/local/bin/gitbridge
rm -f "$WRAPPER"

# Units: keep a backup if a different version exists.
for unit in gitbridge.service gitbridge.timer; do
  target="$UNIT_DIR/$unit"
  source="$SCRIPT_DIR/$unit"
  if [[ -f "$target" ]] && ! cmp -s "$source" "$target"; then
    run cp -a "$target" "$target.bak.$(date +%Y%m%d%H%M%S)"
  fi
  run install -m 0644 "$source" "$target"
done

if [[ -f "$CONFIG_DIR/config.toml" ]]; then
  echo "[skip] $CONFIG_DIR/config.toml exists; not overwritten"
else
  echo "[info] no config installed. Create it from $PREFIX/config.example.toml"
fi

echo
echo "Done. Services were NOT enabled or started."
echo "Next: edit $CONFIG_DIR/config.toml, place 0600 tokens owned by $SERVICE_USER in $CONFIG_DIR/secrets,"
echo "run 'gitbridge doctor', then 'systemctl daemon-reload' and start the timer"
echo "only when you are ready (see docs/en/OPERATIONS.md)."
