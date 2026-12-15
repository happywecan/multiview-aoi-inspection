# 多視角協作下的資訊傳輸與時效：以智慧場域巡檢為例

*Information Sharing and Timeliness in Multi-View Collaboration for Smart-Site Inspection*

> 這是個人研究計畫的前期實作。目前所有結果都來自**模擬或公開資料**，屬於探索階段，不是研究結論。

## 研究問題

移動巡檢設備被貨架或機台擋住視線時，**只在看不清楚時才向固定攝影機請求畫面**，能不能在大幅減少資料傳輸的同時，維持或改善判斷正確率？補充畫面送到時，是否還夠新（資訊年齡 AoI）？

## 方法概要

| 策略 | 說明 |
|---|---|
| `local` | 只用移動設備自己的畫面（單視角基準線） |
| `stream` | 固定攝影機持續傳送每一張畫面 |
| `ondemand` | 本地辨識信心連續偏低時才請求一張畫面；設冷卻時間、等待上限，補充畫面在有效期內可沿用 |

指標：判斷正確率（漏報、誤報）、資料傳輸量、判斷延遲、資訊年齡（AoI）。

## 目前進度

| 實驗 | 內容 | 狀態 |
|---|---|---|
| exp001 | 合成資料上的基準策略比較，建立指標與實驗流程 | ✅ 完成 |
| exp002 | 過時畫面處置（AoI 門檻） | ✅ 完成 |
| exp003 | 多設備請求排程 | ✅ 完成 |
| exp004 | 網路實測與模型比較 | ✅ 本機 Docker 實測完成；Homelab 實體網路未做 |
| exp005 | `tc` 腳本修正版 A/B 量測 | ✅ 完成（模型僅在連續傳送且無丟包時吻合） |
| exp006 | 真實畫面（WILDTRACK）比較三種做法，網路為模擬 | ✅ 完成（限制見實驗日誌） |
| exp007 | exp006 改用真的 TCP 封包重播 | ✅ 單機 Docker 與兩台機器有線區網都完成 |

> **更正**：exp001 的 `ondemand` 在補充畫面抵達前就使用了它，正確率偏高。修正後 2 Mbps／20 ms 由 0.910 降為 0.881，2 Mbps／100 ms 由 0.909 降為 0.861，10 Mbps／20 ms 不變。`results/exp001/` 保留修正前的原始輸出。

**exp001：合成資料上的三種策略比較**（`src/sim.py`，5 個種子取平均，節錄 0% 封包遺失）

| 頻寬 | 延遲 | 策略 | 正確率 | 傳輸量 | 平均 AoI |
|---|---|---|---|---|---|
| 2 Mbps | 20 ms | local | 0.829 | 0 MB | – |
| 2 Mbps | 20 ms | stream | 0.806 | 150 MB | ≈ 79 秒（佇列塞爆） |
| 2 Mbps | 20 ms | ondemand | 0.910 | 6.8 MB | 290 ms |
| 10 Mbps | 20 ms | stream | 0.923 | 150 MB | 100 ms |
| 10 Mbps | 20 ms | ondemand | 0.910 | 6.8 MB | 259 ms |

完整結果：[`results/exp001/summary.md`](results/exp001/summary.md)

**初步觀察**：頻寬足夠時，持續傳送的正確率最高，但傳輸量約是按需請求的 22 倍；按需請求用約 4.5% 的流量，就拿回大部分的正確率提升。頻寬不足（2 Mbps 低於持續傳送所需的 4 Mbps）時，持續傳送的佇列無限累積，畫面嚴重過時，正確率甚至低於只用本地畫面，這正是 AoI 要量的現象。

**限制**：這是玩具模型。辨識結果是依設定的正確率隨機產生，不是真的影像模型；網路是單一 FIFO 瓶頸鏈路的簡化模型；遮擋與障礙物出現的機率是我設定的。數字只能用來檢查實驗流程與指標是否合理，**不能當成研究結論**。

## 怎麼執行

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
python src/sim.py --quick      # 快速確認可以跑
python src/sim.py              # 完整實驗，輸出到 results/exp001/
```

## 目錄結構

```
src/            模擬與實驗程式
experiments/    每個實驗的日誌（目的、設定、結果、解讀、限制）
results/        實驗輸出（CSV 與摘要表）
docs/           文獻筆記、資料來源、待決問題
```

## 參考文獻

1. Yates, R. D., et al. (2021). Age of information: An introduction and survey. *IEEE JSAC, 39*(5), 1183–1210.
2. Hu, Y., et al. (2022). Where2comm: Communication-efficient collaborative perception via spatial confidence maps. *NeurIPS 35*.
3. Wei, S., et al. (2023). Asynchrony-robust collaborative perception via bird's eye view flow. *NeurIPS 36*.
4. Tseng, L.-M., Chen, P.-F., & Wen, C.-Y. (2023). Design of Edge-IoMT network architecture with weight-based scheduling. *Sensors, 23*(20), 8553.
5. Peng, F., et al. (2023). Sensing and communication co-design for status update in multiaccess wireless networks. *IEEE TMC, 22*(3), 1779–1792.
