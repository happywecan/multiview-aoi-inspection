# exp004：Homelab 真實網路 `tc netem` 量測與 Link 模型比較

- **日期**：2026-12-13
- **執行者**：AGY（腳本與分析程式）／Claude（本機 Docker 執行、檢查與解讀）
- **對應研究問題**：`src/sim.py` 中簡化的單一 FIFO `Link` 模型，與真實 Linux 核心網路堆疊（TCP + `tc tbf/netem`）在傳送 50 KB 畫面時的實際抵達時間差異有多大？

## 目的與假設
`exp001` 至 `exp003` 的傳輸延遲皆由 `src/sim.py` 的理想公式 `tx = nbytes * 8 / bw` 加上固定單向延遲計算，忽略了 TCP 封包標頭開銷、慢啟動與 ACK 往返、以及封包遺失觸發的重傳與壅塞視窗回退。本實驗在兩台 Ubuntu VM 之間以 Python TCP socket 實際傳送 200 B 請求與 50 KB 畫面，並以 Linux `tc tbf + netem` 控制頻寬、延遲與遺失率，比較實測往返時間與 `Link` 模型預測的誤差。

預期假設：
1. **0% 封包遺失、無佇列累積（`interval = 1000 ms`）**：實測時間應略高於 `Link` 模型預測（約多出 TCP/IP 標頭開銷 ~3–5%、作業系統排程與基礎 LAN RTT），在低頻寬（2 Mbps）下絕對誤差相對較小，但高頻寬或大延遲下 TCP 視窗與 ACK 機制可能放大差異。
2. **低頻寬高頻率請求（2 Mbps、`interval = 150 ms < 200 ms`）**：佇列開始累積，實測與 `Link` 模型都應觀察到明顯高於單次傳輸的等待時間與 P95 延遲。
3. **5% 封包遺失**：`src/sim.py` 的 `Link` 模型將遺失視為整張畫面直接丟棄（回傳 `None`），但真實 TCP 會在收到遺失通知後進行重傳，因此 `measured_rtt_ms` 將出現大幅拉長與高變異（數百毫秒至秒級長尾），這是理想模型未刻畫的現象。

## 設定
- 資料：真實網路 TCP socket 往返封包（`REQ_BYTES = 200`, `FRAME_BYTES = 50,000`），或尚未取得實測前由 `src/exp004.py` 產出之 `Link` 模型預測基準
- 參數：
  - 頻寬：`[2, 5, 10]` Mbps
  - 單向延遲：`[20, 100]` ms
  - 封包遺失率：`[0.0, 0.05]`
  - 請求間隔：`[1000, 150]` ms（每次量測 30 筆有效樣本，另含 3 筆暖機）
- 種子：`seed = 42`（用於 `Link` 模型遺失模擬）
- 執行指令：
```bash
# 無 Homelab 實測前，先驗證 Link 預測流程：
python src/exp004.py --quick
python src/exp004.py

# 依 docs/homelab-run.md 於兩台 Ubuntu VM 取得 netem_raw.csv 後執行比對：
python src/exp004.py --input results/exp004/netem_raw.csv
```

## 結果
本機兩個 Docker 容器＋`tc tbf/netem`（舊版 `setup_netem.sh`），24 組參數、每組 30 筆，共 720 筆。**不是實體網路，也不是 Homelab。**

完整表格：[`results/exp004/summary.md`](../../results/exp004/summary.md)，原始資料：`results/exp004/netem_raw.csv`。

## 解讀
和 `Link` 模型的差距主要來自三件事，詳見 exp005：
- 量測端要等回應回來才送下一筆（封閉迴路），`Link` 模型假設固定間隔送出（開放迴路）。2 Mbps、150 ms 間隔下兩者不可比（217 ms 對 966 ms）。
- 閒置 1 秒後 TCP 重新慢啟動，使部分組合多出數個往返。
- 有丟包時 TCP 會重傳，`Link` 模型則直接丟掉整筆訊息。

## 限制
1. 預設量測腳本使用 TCP（`SOCK_STREAM` + `TCP_NODELAY`）確保 50 KB 完整傳輸，與 `sim.Link` 整幀直接丟棄的抽象假設在封包遺失時語義不同；若改採 UDP 傳送 50 KB，則會因 IP 分片導致單一封包遺失放大為整幀遺失。
2. 使用「請求－回傳」雙向往返（RTT）配合 Client 端 `time.perf_counter()` 量測，雖然避免了兩台 VM 間的時鐘偏移問題，但無法獨立拆分上行與下行各自的小幅不對稱。
3. 尚未涵蓋真實無線 Wi-Fi / 5G 鏈路的干擾、調變降速與多跳路由。

## 下一步
請 Angelo 依 `docs/homelab-run.md` 在 Proxmox VM 上執行實測並取回 `results/exp004/netem_raw.csv`，再重新執行 `python src/exp004.py --input results/exp004/netem_raw.csv` 完成比較。
