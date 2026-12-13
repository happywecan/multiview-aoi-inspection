# 本機 Docker `tc netem` 容器模擬鏈路指南（exp004）

> **重要聲明：這是單機容器模擬鏈路，不是實體網路。**
>
> 本方案在單一主機上啟動兩個 Docker 容器（`client` 與 `server`），透過 Linux 核心的虛擬乙太網路（`veth` + bridge）與 `tc tbf/netem` 進行封包排程、延遲與遺失模擬，**不包含**實體網卡、實體交換器、無線電干擾、跨機匯流排或真實多跳路由。量測數據僅用於檢驗 `src/sim.py` 之 `Link` 理論模型與真實 Linux 核心 TCP + `tc netem` 堆疊間的行為差異，**不可宣稱為實體網路或 Homelab 硬體實測結果**。

## 設計與隔離限制

本目錄 [`scripts/docker/`](../scripts/docker/) 直接重用 [`scripts/netem/`](../scripts/netem/) 內的 `vm_client.py`、`vm_server.py` 與 `setup_netem.sh`，無需額外 Proxmox VM 即可在本機執行 `exp004` 封包量測：

1. **最小權限**：`client` 與 `server` 容器皆設定 `cap_drop: [ALL]` 與 `cap_add: [NET_ADMIN]`，僅保留執行 `tc` 所需的 `NET_ADMIN` 權限。
2. **獨立網路與無對外埠**：`docker-compose.yml` 建立設為 `internal: true` 的 `netem_net` bridge 網路，僅供 `client` 與 `server` 互通；不對主機開放任何 `ports`，容器亦無法連線外部網路。
3. **無主機路徑掛載**：不掛載任何主機路徑到容器內。量測完成後由主機端腳本 `run_netem.py` 透過 `docker compose exec -T` 讀取容器內 `/tmp/netem_raw.csv`，再寫入主機端 `results/exp004/netem_raw.csv`。
4. **CRLF 相容處理**：`Dockerfile` 建置映像時會自動對 `setup_netem.sh` 去除 Windows checkout 可能產生的 `\r`（CRLF），確保容器內 `bash` 可正常執行。

## 事前需求

- 本機已安裝並啟動 Docker（含 `docker compose` v2，Windows 可使用 Docker Desktop + WSL2 後端）
- 本機 Python 3（已依專案 `requirements.txt` 安裝 `numpy`）

## 執行方式

請在專案根目錄執行：

### 1. 快速驗證（`--quick`）

僅執行與 `src/exp004.py --quick` 對齊的 2 組參數（`bw ∈ {2, 10}` Mbps、`delay = 20 ms`、`loss = 0`、`interval = 1000 ms`，每組 10 筆 + 暖機 3 筆）：

```bash
python scripts/docker/run_netem.py --quick
python src/exp004.py --input results/exp004/netem_raw.csv
```

### 2. 完整量測（對齊 `src/exp004.py` 全參數組合）

依序在 `client` 與 `server` 兩端**雙向對稱**套用 `tc tbf + netem`，涵蓋 `bw ∈ {2, 5, 10}` Mbps、`delay ∈ {20, 100}` ms、`loss ∈ {0.0, 0.05}`、`interval ∈ {1000, 150}` ms 共 24 組參數（每組 30 筆有效樣本 + 暖機 3 筆）：

```bash
python scripts/docker/run_netem.py
python src/exp004.py --input results/exp004/netem_raw.csv
```

完成後會更新 `results/exp004/netem_raw.csv`（封包量測原始紀錄），再由 `src/exp004.py` 產出與 `Link` 模型比對的 `results/exp004/raw.csv` 與 `results/exp004/summary.md`。

> 注意：`run_netem.py` 預設於兩端對稱套用 `tc netem`，對應 `src/exp004.py` 預設的 `symmetric_tc=True` 模式，因此執行 `src/exp004.py` 時**不要**加 `--one-way-tc`。

## 常見問題與限制

- **核心模組需求**：部分極簡 Linux VM 或客製核心若未編譯 `sch_netem` 或 `sch_tbf` 模組，執行 `tc qdisc add` 時可能回報 `RTNETLINK answers: No such file or directory`。在標準 Linux 發行版與 Windows Docker Desktop（WSL2）通常已內建支援。
- **時間與排程雜訊**：在單機執行時，兩個容器共用同一主機 CPU 與核心排程；若主機同時有高負載背景工作，量測到的 RTT 尾端（P95）可能略受本機 CPU 排程影響。
