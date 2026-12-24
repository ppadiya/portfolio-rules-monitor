#!/bin/sh
# Deploy wrapper. This is the single command the systemd service runs.
#
#   /opt/portfolio-monitor/run.sh
#
# It exists so that the secrets live in one file with one set of permissions
# rather than in the systemd unit or the shell history.
# `set -a` exports everything the .env defines for the duration of the run and
# nothing beyond it.
#
# Exit code is the Python process's own: 0 when the run completed (digest sent
# or correctly withheld), non-zero on any failure. systemd keys off that.

set -eu

cd /opt/portfolio-monitor

if [ ! -f ./.env ]; then
    echo "run.sh: /opt/portfolio-monitor/.env is missing — copy .env.example and fill it in" >&2
    exit 78  # EX_CONFIG
fi

set -a
. ./.env
set +a

exec ./.venv/bin/python -m portfolio_monitor "$@"
