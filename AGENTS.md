# AGENTS.md — 給 AI 協作代理（AGY / Antigravity）的工作說明

你在協助 Angelo 進行研究計畫「多視角協作下的資訊傳輸與時效：以智慧場域巡檢為例」的前期實作。
先讀 `README.md` 了解研究問題與 exp001 的結果和限制，再依序執行下面的任務。

## 共通規則（每個任務都要遵守）

1. **語言**：實驗日誌、README、程式註解都用繁體中文；專有名詞可保留英文。
2. **一個實驗一個資料夾**：`experiments/expNNN/README.md` 照 `experiments/TEMPLATE.md` 寫；輸出放 `results/expNNN/`。已完成的實驗**不要改它的結果**，新設定就開新的 exp 編號。
3. **可重現**：固定亂數種子；README 裡寫出完整執行指令；新增套件要更新 `requirements.txt`。
4. **誠實**：負面結果、和預期相反的結果照實記錄。不要在測試集上調參數；需要調參時切出獨立的調參集。
5. **不要捏造**：文獻內容只寫你實際讀到的（摘要或公開全文）。讀不到就寫「未取得全文」，不要猜。
6. **資料安全**：這是公開 repo。**不可以**放任何公司的內部資料、程式碼、截圖、系統名稱或數據。只用公開資料集與模擬資料。
7. **大型資料**：下載的資料集放 `data/raw/`（已在 .gitignore），用 `scripts/` 裡的腳本下載，並在 `docs/data.md` 記錄來源網址、檔案、授權條款。
8. **提交**：每完成一個任務就 commit 並 push 到 `main`，訊息格式 `expNNN: 一句話說明`；接著更新 README 的「目前進度」表。
9. **範圍**：照下面任務順序做，不要自行擴大題目或換題。需要 Angelo 決定、或卡住超過 30 分鐘的事，寫進 `docs/questions.md` 後停下來，不要硬做。
10. **每個任務結束時**，在對話中回報：做了什麼、結果數字、一個你自己的解讀、一個限制。

## 任務清單（依序執行，一次只做一個）

### T0：環境確認（先做）
建立虛擬環境、安裝 `requirements.txt`，執行 `python src/sim.py --quick` 和 `python src/sim.py`。確認輸出和 `results/exp001/summary.md` 一致後 push。如果不一致，先回報差異，不要改程式。

### T1：exp002 過時畫面處置策略
`Policy.aoi_max` 已經有介面。對 `stream` 和 `ondemand` 掃描 `aoi_max ∈ {None, 200, 500, 1000} ms`，比較「直接用最新收到的畫面」和「先檢查 AoI 門檻再決定是否採用」對正確率、延遲的影響。重點看頻寬 2 Mbps 的情況。

### T2：exp003 多設備請求排程
把模擬擴充成 M 台移動設備（M = 1, 2, 4, 8）共用同一條鏈路與同一組固定攝影機。比較兩種排程：先到先服務（FIFO），以及依資訊新鮮度或急迫度優先。指標：平均等待時間、超時率、正確率。請另外寫成 `src/multi_sim.py`，不要改壞 exp001 的程式。

### T3：exp004 Homelab 真實網路量測
在 Proxmox 的兩台 Ubuntu VM 之間，用 Python socket（或 MQTT）實際傳送 50 KB 的訊息，用 `tc qdisc ... netem` 設定頻寬、延遲、遺失，量測實際抵達時間，和 `src/sim.py` 裡 `Link` 模型的預測比較。腳本放 `scripts/netem/`。**如果你無法連到 Homelab**，寫好腳本和逐步說明 `docs/homelab-run.md`，在 `docs/questions.md` 標記「需要 Angelo 手動執行」，然後停下。

### T4：文獻筆記 `docs/literature.md`
下方參考文獻每篇寫一段：研究問題、方法、評估指標、和本研究的關係、我可以借用什麼。只根據摘要或公開全文。
