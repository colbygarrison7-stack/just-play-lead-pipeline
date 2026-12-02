#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_BIN="${PROJECT_DIR}/.venv/bin/python3"
RUNNER="${PROJECT_DIR}/run_daily.py"
LOG_DIR="${PROJECT_DIR}/logs"
PID_FILE="${LOG_DIR}/scheduler.pid"
CRON_TAG="# just-play-lead-pipeline-daily"

mkdir -p "${LOG_DIR}"

usage() {
  cat <<EOF
Usage: ./setup_schedule.sh [install|daemon-start|daemon-stop|status]

Modes:
  install       Install a 6:00 AM daily cron job (falls back to instructions if cron is unavailable)
  daemon-start  Start the built-in Python 6:00 AM daily scheduler in the background
  daemon-stop   Stop the background Python scheduler daemon
  status        Check cron and background scheduler status
EOF
}

CMD="${1:-install}"

case "${CMD}" in
  install)
    if command -v crontab >/dev/null 2>&1; then
      CRON_LINE="0 6 * * * cd ${PROJECT_DIR} && ${PYTHON_BIN} ${RUNNER} --target 60 >> ${LOG_DIR}/cron.log 2>&1 ${CRON_TAG}"
      (crontab -l 2>/dev/null | grep -v "${CRON_TAG}" || true; echo "${CRON_LINE}") | crontab -
      echo "[OK] Installed daily 6:00 AM cron job:"
      crontab -l | grep "${CRON_TAG}"
    else
      echo "[INFO] 'crontab' is not installed on this host."
      echo "       Use './setup_schedule.sh daemon-start' to run the built-in 6:00 AM scheduler daemon instead."
      exit 1
    fi
    ;;

  daemon-start)
    if [[ -f "${PID_FILE}" ]] && kill -0 "$(cat "${PID_FILE}")" 2>/dev/null; then
      echo "[OK] Scheduler daemon is already running (PID $(cat "${PID_FILE}"))."
      exit 0
    fi
    nohup "${PYTHON_BIN}" "${RUNNER}" --daemon --time 06:00 --target 60 \
      >> "${LOG_DIR}/daemon.log" 2>&1 < /dev/null &
    echo $! > "${PID_FILE}"
    echo "[OK] Started 6:00 AM daily scheduler daemon (PID $(cat "${PID_FILE}"))."
    echo "     Logs: ${LOG_DIR}/daemon.log and ${LOG_DIR}/pipeline.log"
    ;;

  daemon-stop)
    if [[ -f "${PID_FILE}" ]]; then
      PID="$(cat "${PID_FILE}")"
      if kill -0 "${PID}" 2>/dev/null; then
        kill "${PID}"
        echo "[OK] Stopped scheduler daemon (PID ${PID})."
      else
        echo "[INFO] Scheduler daemon PID ${PID} was not running."
      fi
      rm -f "${PID_FILE}"
    else
      echo "[INFO] No scheduler PID file found."
    fi
    ;;

  status)
    if command -v crontab >/dev/null 2>&1 && crontab -l 2>/dev/null | grep -q "${CRON_TAG}"; then
      echo "[CRON] Active:"
      crontab -l | grep "${CRON_TAG}"
    else
      echo "[CRON] Not installed."
    fi
    if [[ -f "${PID_FILE}" ]] && kill -0 "$(cat "${PID_FILE}")" 2>/dev/null; then
      echo "[DAEMON] Running (PID $(cat "${PID_FILE}"))."
    else
      echo "[DAEMON] Not running."
    fi
    ;;

  *)
    usage
    exit 1
    ;;
esac
