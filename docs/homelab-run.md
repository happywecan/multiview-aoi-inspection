# Homelab `tc netem` 真實網路量測操作指南（exp004）

本文件說明如何在 Proxmox 的兩台 Ubuntu VM（記為 **VM1 移動端** 與 **VM2 固定攝影機端**）之間，使用 `scripts/netem/` 腳本實際量測 50 KB 訊息傳送時間，並與 `src/sim.py` 的 `Link` 模型預測比對。

## 事前準備
1. 兩台同網段或可互通的 Ubuntu VM（例如 VM1 負責執行 `vm_client.py`，VM2 負責執行 `vm_server.py`）。
2. 在兩台 VM 上確認已安裝 `iproute2`（提供 `tc` 指令）與 `python3`：
   ```bash
   sudo apt-get update && sudo apt-get install -y iproute2 python3
   ```
3. 確認兩台 VM 之間互通的網卡名稱（例如 `ens18` 或 `eth0`）與 IP：
   ```bash
   ip -br addr
   ```
4. 將本專案的 `scripts/netem/` 複製到兩台 VM（或在兩台 VM 上 `git clone` 本 repo）。
5. 記下 **未套用 `tc` 前的基準往返時間**（作為實驗環境底噪參考）：
   ```bash
   # 在 VM1 執行，假設 VM2 IP 為 <VM2_IP>
   ping -c 10 <VM2_IP>
   ```

## 步驟一：在 VM2 啟動固定攝影機回傳伺服器
在 VM2 執行（預設監聽 `0.0.0.0:5005`）：
```bash
python3 scripts/netem/vm_server.py --host 0.0.0.0 --port 5005
```

## 步驟二：套用 `tc netem` 網路限制
`tc qdisc` 僅作用於網卡的**出向（egress）**流量。為了與 `src/sim.py` 中雙向對稱（`uplink` 與 `link` 各套用相同 `Net(bandwidth, delay, loss)`）的設定一致，**請在 VM1 與 VM2 兩端執行相同參數**。

假設網卡名稱為 `eth0`，先測試一組參數（頻寬 2 Mbps、單向延遲 20 ms、遺失率 0%）：
```bash
# 在 VM1 與 VM2 各自執行
sudo bash scripts/netem/setup_netem.sh apply eth0 2 20 0
```

確認規則已生效：
```bash
sudo bash scripts/netem/setup_netem.sh show eth0
```

## 步驟三：在 VM1 執行量測並記錄 CSV
在 VM1 執行（第一組不加 `--append`，建立新的 CSV；後續組別加上 `--append` 寫入同一份檔案）：
```bash
# 1) 2 Mbps, 20 ms, 0% loss, 間隔 1000 ms（無佇列累積）
python3 scripts/netem/vm_client.py --host <VM2_IP> --bw-mbps 2 --delay-ms 20 --loss 0.0 --interval-ms 1000 --count 30 --out results/exp004/netem_raw.csv

# 2) 2 Mbps, 20 ms, 0% loss, 間隔 150 ms（小於 50KB 傳輸時間 200ms，測試佇列累積）
python3 scripts/netem/vm_client.py --host <VM2_IP> --bw-mbps 2 --delay-ms 20 --loss 0.0 --interval-ms 150 --count 30 --out results/exp004/netem_raw.csv --append
```

接著依序切換 `tc` 參數並以 `--append` 量測其餘組合（需同步更新 VM1 與 VM2 的 `setup_netem.sh`）：
- `(bw=2, delay=20, loss=5%)`, `interval=1000` 與 `150`
- `(bw=2, delay=100, loss=0%)`, `interval=1000`
- `(bw=5, delay=20, loss=0%)`, `interval=1000` 與 `150`
- `(bw=5, delay=20, loss=5%)`, `interval=1000`
- `(bw=10, delay=20, loss=0%)`, `interval=1000`

> 提醒：`vm_client.py` 的 `--loss` 參數請填小數（如 `0.05`），而 `setup_netem.sh` 的最後一個參數為百分比（如 `5`）。

## 步驟四：清除 `tc` 規則（重要）
量測完成後，務必在 **VM1 與 VM2** 上清除 `tc qdisc`，避免影響 VM 正常連線：
```bash
sudo bash scripts/netem/setup_netem.sh clear eth0
```

## 步驟五：產出與 `Link` 模型的比較報表
將 VM1 產出的 `results/exp004/netem_raw.csv` 放回本專案目錄後，在專案根目錄執行：
```bash
python src/exp004.py --input results/exp004/netem_raw.csv
```
若先前僅在 VM2 單向套用 `tc netem` 而未在 VM1 套用，請加上 `--one-way-tc`：
```bash
python src/exp004.py --input results/exp004/netem_raw.csv --one-way-tc
```
執行完成後會更新 `results/exp004/summary.md` 與 `results/exp004/raw.csv`，即可將表格貼回 `experiments/exp004/README.md` 並撰寫解讀。
