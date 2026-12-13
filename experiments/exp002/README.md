# exp002：過時畫面處置策略（AoI 門檻掃描）

- **日期**：2026-12-13
- **執行者**：AGY（程式與實驗設計）／Claude（執行、檢查與解讀）
- **對應研究問題**：補充畫面送到時，若資訊年齡（AoI）過大，丟棄過時畫面並退回本地判斷，能否避免多視角協作反而不如單視角基準線？

## 目的與假設
在 `exp001` 中，當頻寬降至 2 Mbps（低於 `stream` 所需的 4 Mbps）時，`stream` 因佇列無限累積導致平均 AoI 高達數十秒，判斷正確率反而低於只用本地畫面的 `local`。本實驗利用 `src/sim.py` 已定義的 `Policy.aoi_max` 介面，針對 `stream` 與 `ondemand` 掃描不同過時門檻，比較「直接採用最新畫面」與「先檢查 AoI 門檻再決定是否採用」在正確率、延遲與過時丟棄數上的差異。

預期假設：
1. **頻寬 2 Mbps 時的 `stream`**：當 `aoi_max=None` 時正確率低於 `local`；一旦設定 `aoi_max ∈ {200, 500, 1000} ms`，多數嚴重過時的畫面會被丟棄（`stale_drops` 上升）並退回使用本地辨識，使正確率回升至接近 `local`，但仍難以超過 `ondemand`。
2. **高頻寬（10 / 20 Mbps）時的 `stream`**：若 `aoi_max` 設得比正常傳輸＋傳播時間更嚴格（如 200 ms 搭配 100 ms 單向延遲），可能連正常畫面也被誤棄而降低正確率；設為 500 或 1000 ms 則影響不大。
3. **`ondemand` 策略**：因本身有冷卻與 `timeout=500 ms` 保護，只有在 200 ms 門檻或低頻寬／高延遲邊界情況才會出現 `stale_drops`，且整體傳輸量仍遠低於 `stream`。

## 設定
- 資料：沿用 `src/sim.py` 的合成世界（`Scenario` 預設參數：完整模式 3000 步 / 300 秒，快速模式 600 步 / 60 秒）
- 參數：
  - 策略：`local`（僅 `aoi_max=None` 作基準）、`stream`、`ondemand`
  - `aoi_max`：`None`（不檢查）、`200 ms`（0.2 s）、`500 ms`（0.5 s）、`1000 ms`（1.0 s）
  - 頻寬：`[2, 5, 10, 20]` Mbps（`--quick` 為 `[2, 10]`）
  - 單向延遲：`[20, 100]` ms（`--quick` 為 `[20]`）
  - 封包遺失率：`[0.0, 0.05]`（`--quick` 為 `[0.0]`）
- 種子：`seed = 0, 1, 2, 3, 4`（`--quick` 為 `seed = 0`）
- 執行指令：
```bash
python src/exp002.py --quick
python src/exp002.py
```

## 結果
完整表格：[`results/exp002/summary.md`](../../results/exp002/summary.md)

2 Mbps、20 ms、遺失 0% 的正確率（`local` = 0.829）：

| 策略 | 不檢查 | 200 ms | 500 ms |
|---|---|---|---|
| stream | 0.806 | 0.829 | 0.829 |
| ondemand | 0.881 | 0.829 | 0.881 |

## 解讀
- 頻寬不足時，AoI 門檻只是讓 `stream` 退回本地判斷（回到 0.829），並沒有超過它。
- 門檻太嚴（200 ms）會把仍然有用的畫面丟掉，`ondemand` 反而退回本地水準。
- `ondemand` 的數字使用修正後的 `sim.py`（畫面抵達後才能使用），因此低於 exp001。

## 限制
1. 仍使用 `src/sim.py` 的玩具世界模型與單一 FIFO 瓶頸鏈路，尚未接入真實影片辨識模型或真實網路封包傳輸。
2. 在 `src/sim.py` 的 `ondemand` 實作中，剛收到補充畫面時會檢查 `aoi_max`，但後續在 `reuse_max`（0.5 秒）內沿用 `held` 畫面時並未再次檢查 `aoi_max`；本實驗忠實沿用 `src/sim.py` 介面，因此 `ondemand` 在 `aoi_max=200 ms` 時的沿用步數仍受 `reuse_max` 影響。

## 下一步
執行 `python src/exp002.py` 產生 `results/exp002/summary.md` 後填入結果與解讀，接著進行 `exp003` 多設備請求排程模擬（`src/multi_sim.py`）。
