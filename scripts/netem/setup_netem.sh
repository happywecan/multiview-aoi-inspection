#!/usr/bin/env bash
# exp004: 在 Ubuntu VM 上設定或清除 Linux tc tbf + netem 網路模擬規則
# 注意：tc qdisc 僅作用於網卡「出向（egress）」封包。
# 若要雙向對稱模擬，請在 Client VM 與 Server VM 兩端都執行 apply。
#
# 用法：
#   sudo bash scripts/netem/setup_netem.sh apply <網卡名稱> <頻寬Mbps> <單向延遲ms> <遺失率百分比>
#   sudo bash scripts/netem/setup_netem.sh clear <網卡名稱>
#   sudo bash scripts/netem/setup_netem.sh show  <網卡名稱>
#
# 範例：
#   sudo bash scripts/netem/setup_netem.sh apply eth0 2 20 0
#   sudo bash scripts/netem/setup_netem.sh apply eth0 5 100 5
#   sudo bash scripts/netem/setup_netem.sh clear eth0

set -euo pipefail

CMD="${1:-}"
IFACE="${2:-}"

if [[ -z "$CMD" || -z "$IFACE" ]]; then
  echo "用法: $0 {apply|clear|show} <iface> [bw_mbps] [delay_ms] [loss_pct]" >&2
  exit 1
fi

case "$CMD" in
  clear)
    tc qdisc del dev "$IFACE" root 2>/dev/null || true
    echo "[OK] 已清除 $IFACE 上的 tc qdisc 規則"
    ;;
  show)
    tc -s qdisc show dev "$IFACE"
    ;;
  apply)
    BW="${3:-}"
    DELAY="${4:-}"
    LOSS="${5:-0}"
    if [[ -z "$BW" || -z "$DELAY" ]]; then
      echo "apply 需要參數: <iface> <bw_mbps> <delay_ms> [loss_pct]" >&2
      exit 1
    fi

    # 先清除舊規則，避免重複掛載失敗
    tc qdisc del dev "$IFACE" root 2>/dev/null || true

    # 第一層 TBF：限制出向頻寬，給予較大 latency 上限讓佇列累積而不被靜默丟包
    tc qdisc add dev "$IFACE" root handle 1: tbf rate "${BW}mbit" burst 64kbit latency 5000ms

    # 第二層 netem：加入固定延遲與封包遺失率
    if awk "BEGIN {exit !($LOSS > 0)}"; then
      tc qdisc add dev "$IFACE" parent 1:1 handle 10: netem delay "${DELAY}ms" loss "${LOSS}%"
    else
      tc qdisc add dev "$IFACE" parent 1:1 handle 10: netem delay "${DELAY}ms"
    fi

    echo "[OK] 已套用規則到 $IFACE: rate=${BW}Mbps, delay=${DELAY}ms, loss=${LOSS}%"
    tc qdisc show dev "$IFACE"
    ;;
  *)
    echo "未知指令: $CMD (僅支援 apply / clear / show)" >&2
    exit 1
    ;;
esac
