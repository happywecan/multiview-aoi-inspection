#!/usr/bin/env bash
# exp005: 校正版 Linux tc tbf + netem 網路模擬設定腳本（實驗設計 A）
# 相較於 scripts/netem/setup_netem.sh（v1）的修正項目：
#   1. apply 前停用網卡 TSO / GSO / GRO 卸載（ethtool -K），避免 64 KB super-packet 扭曲 tc 行為；
#      並在首次 apply 時記錄原始 offload 狀態，於 clear 時恢復。
#   2. 依實測 CONFIG_HZ 動態計算 tbf burst_bytes = max(1600, ceil(BW_Mbps * 1e6 / 8 / HZ))，
#      避免低頻寬因 burst 64kbit（8 KB）免排隊突發而低估序列化延遲，或高頻寬因低於 rate/HZ 而掉速。
#   3. 在子 qdisc netem 顯式設定 limit（預設 5000 封包），彌補 tbf 掛載子 qdisc 後 latency 失效的限制。
#   4. 新增參數範圍檢查與 check 前置環境資訊輸出（CONFIG_HZ / clocksource / offload）。
#
# 注意：tc qdisc 僅作用於網卡「出向（egress）」封包。
# 若要雙向對稱模擬，請在 Client 與 Server 兩端都執行 apply。
#
# 用法：
#   sudo bash scripts/netem/setup_netem_v2.sh check <網卡名稱>
#   sudo bash scripts/netem/setup_netem_v2.sh apply <網卡名稱> <頻寬Mbps> <單向延遲ms> [遺失率百分比]
#   sudo bash scripts/netem/setup_netem_v2.sh clear <網卡名稱>
#   sudo bash scripts/netem/setup_netem_v2.sh show  <網卡名稱>

set -euo pipefail

CMD="${1:-}"
IFACE="${2:-}"
NETEM_LIMIT="${NETEM_LIMIT:-5000}"

if [[ -z "$CMD" || -z "$IFACE" ]]; then
  echo "用法: $0 {apply|clear|show|check} <iface> [bw_mbps] [delay_ms] [loss_pct]" >&2
  exit 1
fi

STATE_FILE="/tmp/netem_v2_offload_${IFACE}.state"

# 偵測核心 CONFIG_HZ；容器環境常無 /boot/config-*，此時採用保守預設 250
detect_hz() {
  if [[ -n "${NETEM_HZ:-}" ]] && [[ "${NETEM_HZ}" =~ ^[0-9]+$ ]] && (( NETEM_HZ > 0 )); then
    echo "${NETEM_HZ} env"
    return 0
  fi

  local krel hz
  krel="$(uname -r)"
  if [[ -r "/boot/config-${krel}" ]]; then
    hz="$(grep -E '^CONFIG_HZ=[0-9]+' "/boot/config-${krel}" | head -n1 | cut -d= -f2 || true)"
    if [[ -n "$hz" ]]; then
      echo "${hz} /boot/config-${krel}"
      return 0
    fi
  fi

  if [[ -r "/proc/config.gz" ]] && command -v gzip >/dev/null 2>&1; then
    hz="$(gzip -dc /proc/config.gz 2>/dev/null | grep -E '^CONFIG_HZ=[0-9]+' | head -n1 | cut -d= -f2 || true)"
    if [[ -n "$hz" ]]; then
      echo "${hz} /proc/config.gz"
      return 0
    fi
  fi

  echo "250 fallback_default"
}

# 讀取並顯示環境時脈與卸載前置資訊（不修改任何規則）
print_env_check() {
  local hz hz_src krel hrt clocksource
  read -r hz hz_src <<< "$(detect_hz)"
  krel="$(uname -r)"

  hrt="unknown"
  if [[ -r "/boot/config-${krel}" ]]; then
    hrt="$(grep -E '^CONFIG_HIGH_RES_TIMERS=' "/boot/config-${krel}" | head -n1 | cut -d= -f2 || echo "unknown")"
  elif [[ -r "/proc/config.gz" ]] && command -v gzip >/dev/null 2>&1; then
    hrt="$(gzip -dc /proc/config.gz 2>/dev/null | grep -E '^CONFIG_HIGH_RES_TIMERS=' | head -n1 | cut -d= -f2 || echo "unknown")"
  fi

  clocksource="unknown"
  if [[ -r "/sys/devices/system/clocksource/clocksource0/current_clocksource" ]]; then
    clocksource="$(cat /sys/devices/system/clocksource/clocksource0/current_clocksource 2>/dev/null || echo "unknown")"
  fi

  echo "[CHECK] iface=${IFACE}, kernel=${krel}, HZ=${hz} (${hz_src}), HIGH_RES_TIMERS=${hrt}, clocksource=${clocksource}"
  if command -v ethtool >/dev/null 2>&1; then
    ethtool -k "$IFACE" 2>/dev/null | grep -E '^(tcp-segmentation-offload|generic-segmentation-offload|generic-receive-offload):' || true
  else
    echo "[WARN] 找不到 ethtool 指令，無法檢查卸載狀態" >&2
  fi
}

# 解析 ethtool -k 單一欄位：若為可修改項目，回傳 on 或 off；若為 [fixed] 則回傳 fixed
query_offload_state() {
  local long_name="$1"
  local line
  line="$(ethtool -k "$IFACE" 2>/dev/null | awk -v k="${long_name}:" '$1 == k {print $0; exit}')"
  if [[ -z "$line" ]]; then
    echo "missing"
  elif [[ "$line" == *"[fixed]"* ]]; then
    echo "fixed"
  elif [[ "$line" == *": on"* ]]; then
    echo "on"
  elif [[ "$line" == *": off"* ]]; then
    echo "off"
  else
    echo "unknown"
  fi
}

# 首次 apply 前儲存可修改的 TSO/GSO/GRO 原始狀態，並關閉卸載
disable_offloads() {
  if ! command -v ethtool >/dev/null 2>&1; then
    echo "[ERROR] setup_netem_v2.sh 需要 ethtool 才能停用 TSO/GSO/GRO" >&2
    exit 1
  fi

  local save_needed=0
  if [[ ! -f "$STATE_FILE" ]]; then
    save_needed=1
    : > "$STATE_FILE"
  fi

  local pair short_name long_name cur_state
  for pair in \
    "tso:tcp-segmentation-offload" \
    "gso:generic-segmentation-offload" \
    "gro:generic-receive-offload"
  do
    short_name="${pair%%:*}"
    long_name="${pair#*:}"
    cur_state="$(query_offload_state "$long_name")"

    if (( save_needed == 1 )) && [[ "$cur_state" == "on" || "$cur_state" == "off" ]]; then
      echo "${short_name} ${cur_state}" >> "$STATE_FILE"
    fi

    if [[ "$cur_state" == "fixed" || "$cur_state" == "missing" ]]; then
      echo "[INFO] ${IFACE} 的 ${short_name}（${long_name}）狀態為 ${cur_state}，略過設定"
    elif [[ "$cur_state" == "off" ]]; then
      echo "[INFO] ${IFACE} 的 ${short_name} 已為 off"
    else
      ethtool -K "$IFACE" "$short_name" off
    fi
  done
}

# 依先前記錄的狀態恢復卸載設定
restore_offloads() {
  if [[ ! -f "$STATE_FILE" ]]; then
    return 0
  fi
  if command -v ethtool >/dev/null 2>&1; then
    local short_name prev_state
    while read -r short_name prev_state; do
      if [[ -n "$short_name" ]] && [[ "$prev_state" == "on" || "$prev_state" == "off" ]]; then
        ethtool -K "$IFACE" "$short_name" "$prev_state" 2>/dev/null || true
      fi
    done < "$STATE_FILE"
  fi
  rm -f "$STATE_FILE"
}

case "$CMD" in
  check)
    print_env_check
    ;;
  clear)
    tc qdisc del dev "$IFACE" root 2>/dev/null || true
    restore_offloads
    echo "[OK] 已清除 $IFACE 上的 tc qdisc 規則並恢復 offload 狀態"
    ;;
  show)
    tc -s qdisc show dev "$IFACE"
    if command -v ethtool >/dev/null 2>&1; then
      ethtool -k "$IFACE" 2>/dev/null | grep -E '^(tcp-segmentation-offload|generic-segmentation-offload|generic-receive-offload):' || true
    fi
    ;;
  apply)
    BW="${3:-}"
    DELAY="${4:-}"
    LOSS="${5:-0}"
    if [[ -z "$BW" || -z "$DELAY" ]]; then
      echo "apply 需要參數: <iface> <bw_mbps> <delay_ms> [loss_pct]" >&2
      exit 1
    fi

    # 參數合法性檢核
    if ! awk -v bw="$BW" -v d="$DELAY" -v loss="$LOSS" -v lim="$NETEM_LIMIT" '
      BEGIN {
        if (bw + 0 <= 0) exit 1;
        if (d + 0 < 0) exit 1;
        if (loss + 0 < 0 || loss + 0 > 100) exit 1;
        if (lim + 0 <= 0) exit 1;
      }'; then
      echo "[ERROR] 參數超出合法範圍: bw=${BW}, delay=${DELAY}, loss=${LOSS}, limit=${NETEM_LIMIT}" >&2
      exit 1
    fi

    # 關閉 TSO / GSO / GRO 卸載
    disable_offloads

    # 依 CONFIG_HZ 計算 burst_bytes = max(1600, ceil(BW_Mbps * 1e6 / 8 / HZ))
    read -r HZ HZ_SRC <<< "$(detect_hz)"
    BURST_BYTES="$(awk -v bw="$BW" -v hz="$HZ" '
      BEGIN {
        raw = (bw * 1000000.0) / 8.0 / hz;
        c = int(raw) + (raw > int(raw) ? 1 : 0);
        print (c > 1600 ? c : 1600);
      }')"

    # 先清除舊規則，避免重複掛載失敗
    tc qdisc del dev "$IFACE" root 2>/dev/null || true

    # 第一層 TBF：依實測 HZ 校正 burst，避免過大突發低估延遲或過小掉速
    tc qdisc add dev "$IFACE" root handle 1: tbf rate "${BW}mbit" burst "${BURST_BYTES}b" latency 5000ms

    # 第二層 netem：顯式指定封包佇列上限 limit，避免預設 limit 1000 在高負載下提前丟包
    if awk -v loss="$LOSS" 'BEGIN {exit !(loss > 0)}'; then
      tc qdisc add dev "$IFACE" parent 1:1 handle 10: netem limit "$NETEM_LIMIT" delay "${DELAY}ms" loss "${LOSS}%"
    else
      tc qdisc add dev "$IFACE" parent 1:1 handle 10: netem limit "$NETEM_LIMIT" delay "${DELAY}ms"
    fi

    echo "[OK] 已套用 v2 規則到 $IFACE: rate=${BW}Mbps, burst=${BURST_BYTES}b (HZ=${HZ}, ${HZ_SRC}), netem_limit=${NETEM_LIMIT}, delay=${DELAY}ms, loss=${LOSS}%"
    tc qdisc show dev "$IFACE"
    ;;
  *)
    echo "未知指令: $CMD (僅支援 apply / clear / show / check)" >&2
    exit 1
    ;;
esac
