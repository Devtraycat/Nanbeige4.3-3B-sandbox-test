#!/usr/bin/env bash
# 🔔 Persistent Watchdog — /space başlangıcı durumunu kalıcı olarak koruyur
#   Ürün: /space/watchdog/watchdog.sh
set -euo pipefail

WATCH_LOG="/space/watchdog/watchdog.log"

echo "[$(date -u)] ⚡ Watchdog başlatıldı — /space durumu izliyorum." >> "$WATCH_LOG"
echo "[$(date -u)] ⚡ Kullanıcı: $(whoami) | Konum: $(pwd)" >> "$WATCH_LOG"

while true; do
    STATUS=$(/space/boot-ready/boot-status.sh | grep "Status" | tail -1)
    DISK=$(df -h /space | awk 'NR==2 {print $5"%"}')
    RAM=$(free -h | awk '/^Mem:/ {print $3" MiB"}')
    PROC_COUNT=$(ps aux | grep -v grep | wc -l)

    echo "[$(date -u)] ⚡ STATUS=$STATUS | DISK=$DISK | RAM=$RAM | PROC=$PROC_COUNT" >> "$WATCH_LOG"

    if [ "$STATUS" = "Status : HEALTHY" ]; then
        echo "   ↳ Normal durum — bekleniyor." >> "$WATCH_LOG"
    elif echo "$STATUS" | grep -qi "critical\|error"; then
        echo "   ⚠️ CRITICAL ALERT — durum teşhis edilmiş!" >> "$WATCH_LOG"
    else
        echo "   ⚠️ Uyarış — sistem durumu dikkatle izleniyor." >> "$WATCH_LOG"
    fi

    sleep 60
done
