#!/usr/bin/env bash
# task-runner.sh — Beklenen input'e atılabilir başlangıç dispatcher
#   Usage: /space/boot-ready/task-runner.sh <TASK>
set -euo pipefail
TASK="${1:-status}"
case "$TASK" in
  status)          /space/boot-ready/boot-status.sh ;;
  create-project)
    mkdir -p /space/project/src
    touch /space/project/CREATED.txt
    echo "✅ Projeyi oluşturdum: /space/project/src"
    ;;
  analyze)       /space/boot-ready/boot-status.sh
    journalctl -x --no-pager 2>/dev/null | tail -8 || echo "  (log yok)"
    ;;
  help)          cat /space/boot-ready/README.md ;;
  *)              echo "❌ Bırakılmış iş: '$TASK'";
                 echo "  Kullanım: $0 {status|create-project|analyze|help}"; exit 1 ;;
esac
