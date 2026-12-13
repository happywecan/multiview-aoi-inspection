# exp005：本機 Docker `tc netem` 參數校正與卸載關閉 A/B 實驗

- **日期**：2026-12-13
- **執行者**：AGY（腳本與分析程式）／Claude（本機 Docker 執行、檢查與解讀）
- **對應研究問題**：修正 `setup_netem.sh` 的 `tbf burst`、顯式 `netem limit` 與關閉網卡卸載（TSO / GSO / GRO）後，Docker 模擬鏈路的實測 RTT、離散度與 `src/sim.py` `Link` 模型預測之誤差是否顯著收斂，或主導誤差其實來自 TCP 協定層？

## 目的與假設
根據 [`docs/survey/netem-validation.md`](../../docs/survey/netem-validation.md) 的「實驗設計 A」，現行 [`scripts/netem/setup_netem.sh`](../../scripts/netem/setup_netem.sh)（對照組 v1）存在三項設定缺陷：
1. `burst 64kbit`（8,000 bytes）在 2 Mbps 下可讓 50 KB 訊息前段免排隊直接釋出，系統性縮短理論序列化時間約 32 ms；反之在高頻寬低 tick 環境下又可能低於 `rate / HZ`。
2. `tbf` 掛載子 qdisc `netem` 後，`tbf latency 5000ms` 不再生效，實際佇列深度回退為 `netem` 預設的 `limit 1000`。
3. 未停用虛擬網卡 TSO / GSO / GRO 卸載，可能將 50 KB 負載合併為 super-packet 送入 `tc` 層。

本實驗在本機 Docker 雙容器（`client` / `server`）環境進行 A/B 對照：
- **對照組（v1）**：使用 `scripts/netem/setup_netem.sh`，維持預設卸載與 `burst 64kbit`，產出 [`results/exp004/netem_raw.csv`](../../results/exp004/netem_raw.csv)。
- **實驗組（v2）**：使用 [`scripts/netem/setup_netem_v2.sh`](../../scripts/netem/setup_netem_v2.sh)，於 `apply` 前關閉 `tso/gso/gro`、依 `CONFIG_HZ` 動態設定 `burst_bytes = max(1600, ceil(BW_Mbps * 1e6 / 8 / HZ))`，並在 `netem` 顯式設定 `limit 5000`，產出 `results/exp005/netem_raw.csv`。
- **比對腳本**：[`src/exp005.py`](../../src/exp005.py) 將 v1、v2 實測數據與 `src/sim.py` 的 `Link` 模型理論預測做逐點比較。

### 執行前預期
1. 在 `bw=2 Mbps, delay=20 ms, loss=0%, interval=1000 ms` 情境下，v2 因消除了 `burst 64kbit`（約 32 ms）免排隊突發，實測平均 RTT 會**高於 v1**，並更貼近「`Link` 理論時間（240.8 ms）+ TCP/IP 標頭開銷（約 +4.6%）」。
2. 因關閉 TSO / GSO / GRO 使 50 KB 負載以標準 MTU 分段進入 `tbf` 與 `netem`，v2 的延遲標準差與離散度（`P95 - P50`）預期**小於或等於 v1**。
3. 在 `loss=0%` 且 `interval=1000 ms` 時，`tc -s qdisc` 統計中的 `dropped` 應為 `0`。

### 失敗判定
1. 若 v2 在 `bw=10 Mbps, loss=0%` 下的有效吞吐量低於設定速率超過 **15%**，或 `tc -s qdisc` 出現非預期 `dropped > 0`，判定為受宿主核心 `HZ`、計時器顆粒度或容器排程雜訊干擾，應先排查宿主計時器設定，暫停以該組數據驗證 `Link` 模型。
2. 若 v1 與 v2 在所有測試點的平均 RTT 與 P95 差距皆小於無 `tc` 基準波動且小於 **5 ms**，表示該環境核心已妥善處理 GSO 分段且 `burst 64kbit` 非主導誤差源，應將後續重心轉往 TCP 慢啟動與封包級重傳拆解（對應實驗設計 B）。

## 設定
- 資料：本機 Docker `veth` + bridge 虛擬網路下之 TCP socket 往返封包（`REQ_BYTES = 200`, `FRAME_BYTES = 50,000`），比較 `results/exp004/netem_raw.csv`（v1）與 `results/exp005/netem_raw.csv`（v2）
- 參數：
  - 頻寬：`[2, 5, 10]` Mbps（`--quick` 為 `[2, 10]`）
  - 單向延遲：`[20, 100]` ms（`--quick` 為 `[20]`）
  - 封包遺失率：`[0.0, 0.05]`（`--quick` 為 `[0.0]`）
  - 請求間隔：`[1000, 150]` ms（`--quick` 為 `[1000]`）
  - 每組有效樣本數：30 筆 + 暖機 3 筆（`--quick` 為 10 筆 + 暖機 3 筆）
- 種子：`seed = 42`（用於 `src/exp005.py` 呼叫 `Link` 模型遺失模擬）
- 執行指令：
```bash
# 1. 對照組（v1，產出 results/exp004/netem_raw.csv；若已有則可跳過）
python scripts/docker/run_netem.py --quick
python scripts/docker/run_netem.py

# 2. 實驗組（v2，產出 results/exp005/netem_raw.csv）
python scripts/docker/run_netem.py --script v2 --quick --out results/exp005/netem_raw.csv
python scripts/docker/run_netem.py --script v2 --out results/exp005/netem_raw.csv

# 3. 產生 v1 / v2 與 Link 模型比較報表（results/exp005/summary.md）
python src/exp005.py --quick
python src/exp005.py
```

## 結果
完整表格：[`results/exp005/summary.md`](../../results/exp005/summary.md)。新舊腳本各 24 組、720 筆。

遺失 0% 的代表組合（平均 RTT，ms）：

| 頻寬 / 延遲 / 間隔 | v1（舊） | v2（修正） | `Link` 預測 |
|---|---|---|---|
| 2 Mbps / 20 ms / 1000 ms | 217.0 | 243.4 | 240.8 |
| 5 Mbps / 20 ms / 150 ms | 111.2 | 120.3 | 120.3 |
| 10 Mbps / 100 ms / 150 ms | 235.8 | 238.2 | 240.2 |
| 10 Mbps / 20 ms / 1000 ms | 121.0 | 122.5 | 80.2 |
| 2 Mbps / 20 ms / 150 ms | 216.9 | 243.3 | 965.8（不可比） |

## 解讀
| 預期／判定 | 結果 |
|---|---|
| 預期 1：2 Mbps 下 v2 較高且更接近模型 | 成立。誤差由 -9.9% 變為 +1.1% |
| 預期 2：v2 離散度小於或等於 v1 | 不成立。標準差 12/24 組、P95−P50 11/24 組較小或持平 |
| 預期 3：無丟包時 `dropped` 為 0 | 成立（快速模式補跑確認，2 組） |
| 失敗判定 1：10 Mbps 有效吞吐量低於設定 15% 以上 | **照字面觸發**（1000 ms 間隔組）。但同樣設定在 150 ms 間隔下正常，原因是 TCP 閒置後慢啟動，不是原先假設的計時器顆粒度 |
| 失敗判定 2：兩版差距皆小於 5 ms | 未觸發 |

- 舊腳本的突發額度確實讓低頻寬的量測偏快。
- 修正後，連續傳送且無丟包的組合和 `Link` 模型大多在幾個百分比內。
- 閒置後傳送與有丟包的情況，模型明顯低估；這是傳輸層行為，調 `tc` 參數解決不了。因此目前 `Link` 模型的結果不能直接代表 TCP 傳輸。

## 限制
1. 本機 Docker 容器（`veth` + bridge）與跨實體主機或虛擬機 `virtio-net` 的中斷合併、NIC 硬體卸載與排程延遲特徵不盡相同。
2. 容器內通常沒有 `/boot/config-$(uname -r)`，若無 `/proc/config.gz`，`setup_netem_v2.sh` 會採用保守預設 `HZ=250`（可透過環境變數 `NETEM_HZ` 覆寫）；此外，本實驗僅透過 `tc -s qdisc` 觀測 `dropped` / `overlimits`，未獨立排除本機基準 `ping` 波動。
3. 本實驗僅隔離 `tc` 參數與卸載層誤差，尚未分離 TCP `tcp_slow_start_after_idle` 與封包級遺失重傳所造成之協定層差異。

## 下一步
量測端改成固定間隔送出（開放迴路），並分開比較 TCP 慢啟動開／關與 UDP，對應 `docs/survey/netem-validation.md` 的實驗設計 B。

