#!/usr/bin/env bash
set -euo pipefail

APP_NAME="vps-latency-probe"
INSTALL_DIR="${INSTALL_DIR:-/opt/${APP_NAME}}"
LOG_RETENTION_DAYS="${LOG_RETENTION_DAYS:-7}"
BACKUP_KEEP_DAYS="${BACKUP_KEEP_DAYS:-7}"
CODE_BACKUP_KEEP_DAYS="${CODE_BACKUP_KEEP_DAYS:-14}"
JOURNAL_MAX_SIZE="${JOURNAL_MAX_SIZE:-50M}"

if [ -d "${INSTALL_DIR}" ]; then
  # Remove Python bytecode caches
  find "${INSTALL_DIR}" -type d -name "__pycache__" -prune -exec rm -rf {} + 2>/dev/null || true
  find "${INSTALL_DIR}" -type f \( -name "*.pyc" -o -name "*.pyo" \) -delete 2>/dev/null || true

  # Remove stale temporary files older than 60 minutes
  find "${INSTALL_DIR}" -maxdepth 2 -type f -name "*.tmp" -mmin +60 -delete 2>/dev/null || true

  # Prune old config backups and code backups
  find "${INSTALL_DIR}" -maxdepth 1 -type f -name "config.json.bak-*" -mtime "+${BACKUP_KEEP_DAYS}" -delete 2>/dev/null || true
  find "${INSTALL_DIR}" -maxdepth 2 -type f -name "*.bak-*" ! -name "config.json.bak-*" -mtime "+${CODE_BACKUP_KEEP_DAYS}" -delete 2>/dev/null || true

  # Remove old probe log files inside INSTALL_DIR if any exist
  find "${INSTALL_DIR}" -maxdepth 2 -type f -name "*.log*" -mtime "+${LOG_RETENTION_DAYS}" -delete 2>/dev/null || true
fi

# Remove old probe-specific log files in /var/log if present
find /var/log -maxdepth 1 -type f -name "${APP_NAME}*.log*" -mtime "+${LOG_RETENTION_DAYS}" -delete 2>/dev/null || true

# Vacuum systemd journal logs to keep disk usage strictly bounded
if command -v journalctl >/dev/null 2>&1; then
  journalctl --vacuum-time="${LOG_RETENTION_DAYS}d" --vacuum-size="${JOURNAL_MAX_SIZE}" >/dev/null 2>&1 || true
fi
