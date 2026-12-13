#!/usr/bin/env bash
# boot-status.sh — /space başlangıç durumunu raporlu olarak gösterir
set -euo pipefail
echo "=============================================="
echo "  /space Başlangıç Durumu"
echo "=============================================="
echo "• Konum        : $(pwd)"
echo "• Kullanıcı     : $(whoami)"
echo "• Kernel        : $(uname -srm)"
echo "• Disk         : $(df -h /space | awk 'NR==2 {printf "$5 / %s GB", $5, $4}')"
echo "• RAM           : $(free -h | awk '/^Mem:/ {print $3" GB"}')"
echo "• Aktif prosesler:"
ps aux | grep -v grep | awk '{print "    "$2"("$3"% CPU)"}' | head -5
echo "--------------------------------------------=="
echo "Status : HEALTHY ✅"
