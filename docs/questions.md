# 待 Angelo 決定或協助的問題

（AI 代理卡住或需要決策時寫在這裡）

## 1. [exp004 / T3] Homelab 兩台 Ubuntu VM 真實網路量測（需要 Angelo 手動執行）
- **原因**：本執行環境無法連線至 Proxmox Homelab，且不可執行網路與系統指令。
- **已完成項目**：
  - 網路限速／延遲／遺失腳本：[`scripts/netem/setup_netem.sh`](../scripts/netem/setup_netem.sh)
  - VM2 伺服器與 VM1 客戶端量測腳本：[`scripts/netem/vm_server.py`](../scripts/netem/vm_server.py)、[`scripts/netem/vm_client.py`](../scripts/netem/vm_client.py)
  - 操作步驟說明：[`docs/homelab-run.md`](homelab-run.md)
  - 實測 vs `Link` 模型比對程式：[`src/exp004.py`](../src/exp004.py)
- **需要協助項目**：
  1. 請確認兩台 Ubuntu VM 互通的網卡名稱（如 `eth0` 或 `ens18`）與 IP，並依 `docs/homelab-run.md` 執行量測。
  2. 決定是否要在兩台 VM **雙向對稱**套用 `tc netem`（建議，最貼近 `src/sim.py` 的 `uplink + link` 假設），或僅在 VM2 單向套用（比對時需加 `--one-way-tc`）。
  3. 取得 `results/exp004/netem_raw.csv` 後放回專案目錄，再執行 `python src/exp004.py --input results/exp004/netem_raw.csv`。

## 2. [文獻筆記 / T4] 5 篇參考文獻之摘要與全文取得
- **原因**：專案資料夾內目前僅有 `README.md` 所列之 5 筆書目，無對應摘要或公開全文檔案；依規範不得憑記憶補寫，因此 `docs/literature.md` 目前皆標記為「未取得全文」。
- **需要協助項目**：請提供 5 篇文獻的公開 PDF 或摘要文字（例如放入本機暫存文字檔或直接貼上摘要），後續即可補齊 `docs/literature.md` 的五個分析欄位。
