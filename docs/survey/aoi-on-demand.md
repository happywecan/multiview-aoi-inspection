# 頻寬受限下的按需請求與 AoI 感知排程最佳化調查

> 本文件由 AI 代理搜尋整理，數字與內容尚未逐篇核對；引用前請打開原文確認。

> 本調查聚焦於「頻寬受限下如何最佳化按需請求（on-demand / pull-based）與資訊年齡（Age of Information, AoI）感知排程」，涵蓋**門檻與查詢導向（Threshold / QAoI / Whittle Index）**、**Lyapunov 漂移加懲罰（Drift-Plus-Penalty, DPP）**、以及**學習式排程（RL / DRL）**三大路線。
>
> **記錄原則**：所有文獻出處、資料／模擬設定與數值均僅依實際檢索到之公開摘要或全文內容撰寫；未取得確切數值或細節者一律標註「**未確認**」，不推估或補寫。

---

## 一、專案現況與問題對照

目前本專案在 [`src/sim.py`](../../src/sim.py) 與 [`src/multi_sim.py`](../../src/multi_sim.py) 已建立單設備與多設備（$M \in \{1, 2, 4, 8\}$）的離散時間／事件模擬基準：

1. **單設備（`exp001` / `exp002`）**：`ondemand` 依賴固定開迴路門檻（`low_conf_k=3`、`cooldown=5`、`reuse_max=0.5`、`timeout=0.5`、`aoi_max`）。當 `aoi_max=200 ms` 過嚴時，會誤棄仍有價值的補充畫面，使 2 Mbps 下的正確率從 `0.881` 退回 `local` 基準的 `0.829`。
2. **多設備（`exp003`）**：8 台設備共用 2 Mbps、20 ms、0% 遺失鏈路時，`fifo` 超時率高達 `0.511`（正確率 `0.856`）；加入過期剔除與排序後，`urgency`（EDF）與 `freshness`（LCFS）將超時率降至 `0.111` 與 `0.132`，正確率小幅提升至 `0.872` 與 `0.873`。然而現行做法仍缺少**跨設備長期頻寬／超時公平性約束**與**隨壅塞動態調整的請求門檻**。

以下彙整 7 個實際檢索到的代表性最佳化做法，檢視其證據強度、評估疑慮與本專案適配性。

---

## 二、7 個代表性最佳化做法比較

### 做法總覽

| # | 路線 | 核心方法 | 驗證環境／資料 | 主要回報指標 | 本專案適用度 |
|---|---|---|---|---|---|
| 1 | 門檻／按需（QAoI） | Pull-based MDP 與 QAoI 最佳化 | 合成 Monte-Carlo 模擬 | 顯著降低平均與最差查詢感知年齡（精確值未確認） | **高**（修正目標函數與節流機制） |
| 2 | 門檻／Whittle Index | 多使用者 QAoI 門檻型策略與 Whittle Index | 100,000 次 Monte-Carlo 合成模擬 | 顯著優於基準並逼近 DP 最適解（精確值未確認） | **高**（可直接升級多設備排序） |
| 3 | Lyapunov 最佳化 | Drift-Plus-Penalty（DPP）＋ Max-Weight | 合成無線廣播模擬（$M \in \{5..30\}$） | DPP 與隨機策略具 2 倍競爭比；Max-Weight 4 倍；Whittle 8 倍 | **極高**（第 1 順位實驗設計） |
| 4 | Lyapunov ＋ DRL | 雙跳中繼 DPP-SP ＋ CMDP / D3QN | 合成多源中繼模擬 | 加權平均 AoI 最高改善達 **91%** | **中**（取 DPP-SP，暫緩 D3QN） |
| 5 | 結構增強型 DRL | 單調／門檻結構融入動作選擇與損失函數 | 合成遠端狀態估計傳輸模擬 | 訓練時間減少 **50%**，估計 MSE 降低 **10%–25%** | **中**（未來接真實影像時可用） |
| 6 | 無模型 RL（CMDP） | DQN / SARSA-LFA / UCRL2 對比 Whittle Index | 合成多使用者模擬（$M=3$，HARQ） | 平均 AoI 隨資源上限 $\lambda$ 放寬單調下降，DQN 逼近 WI（精確值未確認） | **低**（小規模驗證，較難直接擴展） |
| 7 | Lyapunov ＋ PPO（多攝影機） | Age-of-Latent（AoL）＋ TWI 視窗 ＋ PPO | 倉庫多攝影機 RF 資料集 | 取得最優 AoL-資源權衡並抗長期斷線（精確值未確認） | **中長期高**（接軌真實多視角影片） |

---

### 1. Pull-Based 查詢時效最佳化（QAoI + Token Bucket MDP）
- **論文**：Chiariotti, F., Holm, J., Kalør, A. E., Soret, B., Jensen, S. K., Pedersen, T. B., & Popovski, P. (2021/2022). *Query Age of Information: Freshness in Pull-Based Communication*.
- **出處網址**：<https://arxiv.org/abs/2105.06845>
- **核心做法**：指出傳統 push-based AoI 在「無人查看時」仍懲罰資訊過時，造成頻寬浪費；因此提出 **QAoI（Age of Information at Query）**，僅在查詢實際到達的時刻衡量年齡，並以含代幣桶（token bucket）資源限制與封包抹除通道的 MDP 求解排程與更新門檻。
- **用了什麼資料**：純數學／Monte-Carlo 合成模擬（Sec. VI），非真實影像資料集。參數包含最大年齡截斷 $\Delta_{\max} = 100 \times T_q$、代幣桶上限 $B = 10$（如補充率 $\mu_b = 0.2$）、折扣因子 $\lambda = 0.95$，測試週期性查詢與有限狀態 Markov 隨機查詢，以及常數錯誤率（如 $\varepsilon = 0.2$）、時變錯誤率與 Gilbert-Elliott 突發錯誤通道。
- **回報的數字**：摘要與模擬章節結論指出，相較傳統 push-based AoI 最佳化，QAoI 最佳化顯著降低接收端的平均與最差情況（worst-case / tail）感知年齡；各圖表的精確百分比或絕對數值在目前檢索資訊中**未確認**。
- **資料洩漏或評估上的疑慮**：無訓練／測試切分洩漏（屬已知模型參數之 MDP 求解），但存在評估假設限制：假設系統事先精確掌握查詢到達的週期或 Markov 轉移機率與通道錯誤率；此外模型以單一傳輸鏈路為主，未涵蓋多台移動設備競爭同一佇列的隊頭阻塞。
- **能不能用在本專案**：**可以，且直擊核心概念**。本專案的 `ondemand` 僅在連續低信心時才需要固定攝影機補充畫面，本質即為 pull-based 查詢問題。我們應把優化目標從一般 `aoi_mean_ms` 對齊到「低信心決策時刻的 QAoI」，並可直接借用其**代幣桶（token bucket）**限制單設備或全域的請求突發量。

---

### 2. 多設備查詢時效的門檻策略與 Whittle Index
- **論文**：Liu, J., & Chen, H. (2024). *Optimizing AoI at Query in Multiuser Wireless Uplink Networks: A Whittle Index Approach*.
- **出處網址**：<https://arxiv.org/abs/2411.02108>
- **核心做法**：在頻寬／可用通道受限的多設備 pull-based 上行網路中，使用二元 Markovian 查詢到達模型與不可靠無線通道。作者透過 Lagrangian relaxation 將高維多設備 MDP 拆解為獨立的二維子 MDP，證明子問題具 unichain 性質且最適策略為**門檻型（threshold-type）結構**，進而推導出低複雜度的 **Whittle Index** 來決定每時隙服務哪幾台設備。
- **用了什麼資料**：純合成隨機模擬（非真實資料集），每個設定點以 **100,000 次 Monte-Carlo 模擬**取平均；具體設備數 $N$、通道數或查詢機率數值組合在目前檢索資訊中**未確認**。
- **回報的數字**：論文報告所提 Whittle Index 策略在 100,000 次模擬平均下顯著優於標準啟發式基準（如隨機與最大年齡貪婪），並達成逼近動態規劃（DP）最適解的效能；確切 QAoI 數值與提升幅度**未確認**。
- **資料洩漏或評估上的疑慮**：無資料洩漏問題。評估上的主要限制在於假設各使用者的查詢過程彼此獨立且符合平穩（stationary）二元 Markov 鏈，與真實倉儲／產線中「多台巡檢車同時駛入同一貨架盲區」造成的相關突發遮擋有所不同。
- **能不能用在本專案**：**可以（高度適用 `src/multi_sim.py`）**。可作為比現行 `urgency` / `freshness` 更具理論基礎的多設備優先權索引：把「設備目前是否仍處於低信心狀態（查詢機率高）」、「距離上次取得新鮮補充的時間」與「鏈路成功機率」結合成門檻型指數。

---

### 3. Lyapunov Drift-Plus-Penalty 與 Max-Weight（含理論競爭比保證）
- **論文**：Kadota, I., Sinha, A., Uysal-Biyikoglu, E., Singh, R., & Modiano, E. (2018/2019). *Scheduling Policies for Minimizing Age of Information in Broadcast Wireless Networks* / *Scheduling Algorithms for Optimizing Age of Information in Wireless Networks With Throughput Constraints*.
- **出處網址**：<https://arxiv.org/abs/1801.01803>（同系列研究另見 <https://arxiv.org/abs/1803.06471>）
- **核心做法**：在單跳不可靠無線網路中同時最小化加權平均 AoI 並滿足各節點的長期吞吐量（timely-throughput）下限。利用 **Lyapunov 最佳化（Drift-Plus-Penalty, DPP）** 為每台設備的約束違反量建立**虛擬佇列（virtual queues）**，將長期隨機最佳化分解為每個時隙低複雜度的即時排程規則（同時分析 Randomized、Max-Weight、DPP 與 Whittle's Index）。
- **用了什麼資料**：純合成多節點無線廣播模擬，網路規模涵蓋 $M \in \{5, 10, 15, 20, 25, 30\}$（固定規模評估常用 $M = 15$ 或 $M = 30$），搭配不同通道成功機率與吞吐量約束參數 $\epsilon$。
- **回報的數字**：給出可證明的最差情況競爭比（competitive ratio）上界：相較理論下界，**Drift-Plus-Penalty 政策保證在 2 倍以內**、Randomized 為 2 倍、Max-Weight 為 4 倍、Whittle's Index 為 8 倍；模擬結果亦顯示 Max-Weight 與 Drift-Plus-Penalty 顯著優於 Randomized 與 Whittle 基準並貼近理論下界（各圖表具體數值**未確認**）。
- **資料洩漏或評估上的疑慮**：無資料洩漏問題。評估上的落差在於其採用「同步固定時隙」與「固定封包傳輸時間」模型，未包含本專案 `src/multi_sim.py` 中的 `FRAME_BYTES`（50 KB）連續排隊耗時、上行請求延遲以及 `timeout=500 ms` 主動棄單機制。
- **能不能用在本專案**：**極度適合**。Lyapunov DPP 不需預知遮擋機率或查詢分布，只需要針對每台設備維護「超時率／未滿足請求配額」的虛擬佇列 $Q_m(t)$ 與當前新鮮度損失，即可在 `src/multi_sim.py` 同時處理排程優先權與公平性，且實作僅需數十行程式碼。

---

### 4. Lyapunov Drift-Plus-Penalty 結合 CMDP／D3QN（資源受限多源中繼排程）
- **論文**：Zakeri, A., Moltafet, M., Leinonen, M., & Codreanu, M. (2022/2023). *Minimizing the AoI in Resource-Constrained Multi-Source Relaying Systems: Dynamic and Learning-based Scheduling*.
- **出處網址**：<https://arxiv.org/abs/2203.05656>
- **核心做法**：針對有長期平均傳輸資源上限的多源雙跳中繼系統，提出兩套方案：(1) 系統統計已知時，採 **Lyapunov Drift-Plus-Penalty 排程（DPP-SP）** 透過虛擬佇列控管資源約束並維持經典 $[O(1/V), O(V)]$ 效能權衡；(2) 統計未知時，將問題轉為 CMDP 並以 **Dueling Double Deep Q-Network（D3QN）** 學習無模型策略。
- **用了什麼資料**：合成多源中繼無線模擬（包含來源數 $N$、Bernoulli 封包到達率 $\mu$、兩跳通道成功率 $p_1, p_2$ 與平均資源預算）；具體圖表參數細節**未確認**。
- **回報的數字**：模擬顯示所提 DPP 與學習式排程在相同資源約束下，相較基準策略（如貪婪或輪詢）在加權平均 AoI 上達到**最高 91% 的效能改善**，且 DPP-SP 逼近高複雜度的 CMDP 解。
- **資料洩漏或評估上的疑慮**：「最高 91%」屬特定高負載或與較弱基準（簡易輪詢／貪婪）對比的峰值幅度，未確認是否與包含主動過期剔除的強啟發式（如 EDF＋admission control）比較；此外，D3QN 若在同一組固定統計參數環境反覆訓練與評估，容易低估分布偏移時的退化風險。
- **能不能用在本專案**：**DPP-SP 部分可直接採用，D3QN 暫不優先**。本專案「移動設備上行請求 $\rightarrow$ 固定攝影機端排隊 $\rightarrow$ 下行回傳畫面」具備類似兩階段資源瓶頸特性，DPP-SP 的虛擬佇列與權衡參數 $V$ 可直接落地；D3QN 在目前合成模擬階段效益低於直接實作解析／控制排程。

---

### 5. 結構增強型 DRL（將門檻結構寫入 DRL 探索與損失函數）
- **論文**：Chen, J., Liu, W., Quevedo, D. E., Khosravirad, S. R., Li, Y., & Vucetic, B. (2022). *Structure-Enhanced Deep Reinforcement Learning for Optimal Transmission Scheduling*.
- **出處網址**：<https://arxiv.org/abs/2212.12704>
- **核心做法**：先在理論上證明受限無線排程的最適策略對 AoI 與通道狀態具有單調／門檻（threshold）結構，再把該結構性質直接嵌入 DRL：一方面在探索期以門檻引導動作選擇（structure-enhanced action selection），另一方面在損失函數加入違反結構的懲罰項（structure-enhanced loss），避免神經網路耗費大量樣本重新摸索已知結構。
- **用了什麼資料**：遠端狀態估計與無線感測器排程之合成模擬（具體感測器數與通道參數細節**未確認**）。
- **回報的數字**：相較標準基準 DRL 演算法，結構增強型 DRL **節省 50% 訓練時間**，並將遠端估計均方誤差（MSE）降低 **10% 至 25%**。
- **資料洩漏或評估上的疑慮**：主要評估對象為「標準 DRL vs. 結構增強 DRL」，若未同步比較「直接使用解析門檻的啟發式策略」，不易判斷神經網路相較純門檻規則的實際淨增益；且在真實環境發生非平穩（non-stationary）狀態漂移時，預先寫死的單調結構假設可能受限。
- **能不能用在本專案**：**中期具參考價值**。若未來進入真實影片與多變網路環境而需要導入 DRL，先驗證門檻性質再做動作遮罩或結構正則化，遠比直接套用黑箱 DQN/PPO 安全且穩定。

---

### 6. 受限多使用者網路之無模型 RL（DQN / SARSA-LFA / UCRL2）
- **論文**：Ceran, E. T., Gündüz, D., & György, A. (2021). *A Reinforcement Learning Approach to Age of Information in Multi-User Networks with HARQ*.
- **出處網址**：<https://arxiv.org/abs/2102.09774>
- **核心做法**：在通道錯誤統計未知、且存在長期平均傳輸次數約束 $\lambda$ 的條件下，比較無模型／模型學習型 RL（**DQN**、線性函數近似之平均代價 **SARSA-LFA**、**UCRL2-VI**）與已知統計時之 **Whittle Index（WI）** oracle 基準，並處理 ARQ 與 HARQ 重傳機制下的多使用者 AoI 最小化。
- **用了什麼資料**：純合成多使用者模擬，主要設置為 **$M = 3$ 位使用者**、最大重傳次數 $r_{\max} = 3$、一般化 HARQ 錯誤模型 $g_j(r) = \frac{j-1}{M}\cdot 2^{-r}$，每回合（episode）長 **1,000 個時間步**。
- **回報的數字**：平均 AoI 隨資源上限 $\lambda$ 增加而單調下降；UCRL2-VI 比 SARSA 需更少回合即可收斂（但單次更新計算量顯著更高）；DQN 經 $\epsilon$-greedy 衰減調參後可逼近 Whittle Index 基準（具體曲線數值**未確認**）。
- **資料洩漏或評估上的疑慮**：實驗規模僅 $M = 3$，未驗證 $M \ge 8$ 時狀態／動作空間膨脹的擴展性；此外，RL 超參數（探索率衰減、學習率、Lagrangian 乘子更新步長）若未切分獨立的驗證情境即直接在評估環境微調，容易造成過度樂觀的收斂表現。
- **能不能用在本專案**：**目前僅適合作為方法論對照**。其資源約束乘子概念與本專案相通，但在 $M \in \{1, 2, 4, 8\}$ 與高頻寬變動條件下，直接訓練 DQN 的工程複雜度與種子不穩定性高於 Lyapunov DPP 與 Whittle Index。

---

### 7. 無線多攝影機協作感知：Lyapunov + PPO（Age-of-Latent 與動態視窗）
- **論文**：Lin, C.-Y., Liao, W., Samarakoon, S., & Bennis, M. (2026). *Joint Age-of-Latent and Resource Minimization for Wireless Multi-Camera Perception With Temporal Window Selection*（**CoLA**）.
- **出處網址**：<https://arxiv.org/abs/2608.09411>
- **核心做法**：針對頻寬嚴格受限的多攝影機無線協作感知，將傳統「原始畫面年齡（raw AoI）」推廣為與下游特徵不確定度掛鉤的 **Age-of-Latent（AoL）**。採雙層最佳化：任務層（task-level）使用 **Lyapunov 最佳化**依資源成本與預測不確定度動態決定時間整合視窗（Temporal Window of Integration, TWI）；時隙層（slot-level）使用 **PPO** 控制通訊與電力資源分配，並在攝影機長時間斷線時維持潛在特徵預測。
- **用了什麼資料**：**倉庫多攝影機 RF 資料集（warehouse multi-camera RF dataset）**，模擬多視角無線感知、動態更新可用性與嚴重攝影機斷線（outage）；資料集大小與具體百分比數值在目前檢索範圍內**未確認**。
- **回報的數字**：在倉庫多攝影機資料集實驗中，CoLA 能依攝影機可用性動態調整 TWI，相較比較基準取得最有利的 AoL 與資源成本權衡，並在嚴重斷線下保持穩定預測效能（具體數值**未確認**）。
- **資料洩漏或評估上的疑慮**：多攝影機影片與 RF 序列具高度時間自相關與場域背景相依性，若資料集未依獨立時間段或獨立物理區域切分訓練／測試集，PPO 與特徵預測器極易記憶背景與固定遮擋週期；另若未做消融實驗（單獨測 Lyapunov-TWI 與單獨測 PPO），難以區分效能來自表徵設計（AoL）還是排程器。
- **能不能用在本專案**：**中長期最貼近智慧場域巡檢方向**。目前 `src/sim.py` 仍是合成預測結果，尚無真實影像與潛在特徵；但可先吸收其「任務層 Lyapunov 動態控制視窗（對應本專案 `reuse_max` 與過時門檻）＋不確定度加權新鮮度」概念，待專案接入真實影片重播後再延伸至 AoL 與 PPO。

---

## 三、前 2 名排序與可直接實作的實驗設計

### 排序依據（針對本專案現階段）
本專案目前處於「已完成合成模擬 `exp001`–`exp003`、待執行 `exp004` Homelab 網路量測、尚未接入真實影像模型」的階段。在此階段，**無模型 DRL（如 DQN/D3QN/PPO）容易過擬合玩具世界機率參數且調參成本高**；相對地，能直接利用現有 `src/multi_sim.py` 佇列與決策狀態、具備理論保障、且可明確切分調參集與測試集的方法價值最高：

1. **第 1 名：Lyapunov Drift-Plus-Penalty（DPP）跨設備公平與擁塞感知排程**（整合做法 3 與做法 4 之 DPP-SP）
   - **理由**：無須知道遮擋轉移機率或訓練神經網路，只需替每台設備維護一個「超時／飢餓虛擬佇列」並最小化每步 Drift-Plus-Penalty 上界，就能同時解決 `exp003` 中「低頻寬下多設備超時率仍高（`0.111`–`0.511`）」與「設備間資源分配無長期約束」兩大問題。
2. **第 2 名：QAoI 導向自適應門檻與近似 Whittle Index 排程**（整合做法 1 與做法 2）
   - **理由**：針對 `exp002` 發現「固定 `aoi_max=200 ms` 過嚴反而傷及正確率」與 `exp003`「各設備以固定 `low_conf_k`/`cooldown` 無差別送出請求導致擁塞」的痛點，改以**查詢時刻新鮮度（QAoI）**為指標，加入**隨佇列／估計延遲調整的動態門檻與代幣桶節流**，搭配近似 Whittle Index 做下行排序。

---

### 實驗設計 A（第 1 名）：`exp005` — Lyapunov DPP 多設備排程與請求准入控制

#### 1. 對應程式與模組介面
- 新增獨立腳本 `src/exp005_lyapunov.py`（匯入 `src.sim` 與 `src.multi_sim` 資料結構，不修改已完成之 `exp001`–`exp003` 程式碼與輸出），結果輸出至 `results/exp005/`，實驗日誌寫入 `experiments/exp005/README.md`。

#### 2. 演算法實作規格（可直接寫入程式）
在 `run_multi` 架構中新增策略 `"lyapunov_dpp"`，於每個決策步 $t$ 與下行傳輸時機運作如下：
1. **每台設備維護兩個狀態量**：
   - **查詢未滿足年齡（QAoI 罰則狀態）$A_m(t)$**：若設備 $m$ 處於低信心（`lows[m][t] == True`）且未持有有效補充畫面，$A_m(t)$ 隨步數累積（或等於 `now - last_good_t[m]`）；非低信心或剛獲新鮮畫面時重置為 $0$。
   - **超時／服務赤字虛擬佇列 $Q_m(t)$**：代表設備 $m$ 長期超時率超過目標上限 $\tau_{\max}$（例如 $\tau_{\max} = 0.08$）的累積赤字，每當設備 $m$ 發起請求或發生超時時更新：
     $$Q_m(t+1) = \max\big(Q_m(t) + \mathbb{I}[\text{timeout}_m(t)] - \tau_{\max} \cdot \mathbb{I}[\text{req}_m(t)],\; 0\big)$$
2. **下行排程權重（取代純 EDF / LCFS）**：
   - 先保留 `exp003` 的必然超時過期剔除（`est_arr > r.deadline` 直接丟棄並計入超時與 $Q_m$ 更新）。
   - 對剩餘可行請求 $r$（來自設備 $m$），依 Drift-Plus-Penalty 衍生之動態權重挑選最大者服務：
     $$\text{Score}(r) = \Big(V \cdot A_m(t) + Q_m(t)\Big) \cdot (1 - \text{loss}) \cdot \text{slack\_factor}(r)$$
     其中 `slack_factor(r)` 為剩餘寬裕度指標（例如 `1.0` 若可及時送達；若需區分緊迫度可取 $1 / \max(\text{deadline} - \text{est\_arr}, \Delta_{\min})$），並以 `V` 控制「壓低整體低信心年齡」與「壓平各設備超時赤字」的權衡。
3. **上行請求准入節流（Congestion-Aware Admission）**：
   - 移動端發送請求前，依據已知或近期量測到的下行佇列忙碌程度 `downlink_busy - now`：若預估排隊加傳輸加單向延遲已超過 `timeout`，或全域未結案請求數過載且 $Q_m(t)$ 未顯著落後，則暫緩發送請求（節省上行頻寬與無效排隊），改為記錄本地回退。

#### 3. 參數掃描與嚴格資料切分（避免在測試集調參）
- **獨立調參集（Tuning Set）**：使用 `seed ∈ {100, 101, 102, 103, 104}`，在瓶頸情境（$M \in \{4, 8\}$、頻寬 `2 Mbps`、延遲 `{20, 100} ms`、遺失 `{0.0, 0.05}`）掃描 $V \in \{0.1, 0.5, 1.0, 5.0\}$ 與 $\tau_{\max} \in \{0.05, 0.10\}$，選出綜合「正確率最高且最差設備超時率低於上限」的單一固定 $(V^*, \tau_{\max}^*)$。
- **鎖定後測試集（Test Set）**：鎖定 $(V^*, \tau_{\max}^*)$ 後，沿用 `exp003` 的 `seed ∈ {0, 1, 2, 3, 4}`（擴充為 `{0..9}` 更佳）跑完整網格：
  - $M \in \{1, 2, 4, 8\}$
  - 頻寬 `{2, 5, 10} Mbps`、延遲 `{20, 100} ms`、遺失 `{0.0, 0.05}`
  - 對照策略：`fifo`、`urgency`、`freshness`、`lyapunov_dpp`

#### 4. 評估指標
- 沿用 `exp003` 所有指標：`accuracy`、`wait_mean_ms`、`queue_wait_ms`、`timeout_rate`、`aoi_mean_ms`、`MB_sent`、`dropped_doomed`。
- **新增指標**：`qaoi_mean_ms`（僅在 `lows[m][t] == True` 的決策步統計之畫面年齡）與 `worst_dev_timeout_rate`（單一測試回合中所有設備裡最差的超時率，檢驗公平性）。

#### 5. 事先預期與失敗判定
- **事先預期**：
  1. 在高負載低頻寬（$M=8$、2 Mbps、20 ms、0% 遺失），`lyapunov_dpp` 應透過上行准入節流與虛擬佇列平衡，使 `timeout_rate` 低於 `urgency`（`0.111`）與 `freshness`（`0.132`），且 `worst_dev_timeout_rate` 顯著低於 `freshness`（防止特定設備長期餓死）。
  2. 正確率至少維持與 `urgency`/`freshness` 同水準（`>= 0.872`），目標提升至 `0.875–0.885` 區間，同時因減少註定超時的無效上行請求，總傳輸量 `MB_sent` 略微下降或持平。
  3. 當頻寬 $\ge 5$ Mbps 時，應收斂至與 `urgency`/`freshness` 無顯著差異，不造成額外延遲。
- **失敗判定（任一成立即判定本設計未達預期，需回退檢討）**：
  1. 在 $M=8$、2 Mbps、20 ms 測試集上，`lyapunov_dpp` 正確率低於 `urgency`（`0.872`）超過 `0.003`（或退化至接近 `fifo` 的 `0.856`），代表准入節流過度保守、錯失有效補充畫面。
  2. 在調參集（`seed 100–104`）選出的 $(V^*, \tau_{\max}^*)$ 移至測試集（`seed 0–4`）或 `loss=0.05` 情境時，`timeout_rate` 反較 `urgency` 上升或 `worst_dev_timeout_rate` 惡化，代表虛擬佇列規則對高遺失率／種子變異不穩健。
  3. 即使在 $M=8$、2 Mbps 下，相較 `urgency` 在 `accuracy`、`timeout_rate` 與 `worst_dev_timeout_rate` 三者皆無統計上的改善幅度（例如所有差距均小於跨種子標準差）。

---

### 實驗設計 B（第 2 名）：`exp006` — QAoI 導向自適應門檻與近似 Whittle Index 排程

#### 1. 對應程式與模組介面
- 新增獨立腳本 `src/exp006_qaoi_threshold.py`（匯入 `src.sim` 與 `src.multi_sim`，不改動已完成實驗），結果輸出至 `results/exp006/`，日誌寫入 `experiments/exp006/README.md`。

#### 2. 演算法實作規格（可直接寫入程式）
結合 `exp002` 過時門檻問題與 `exp003` 多設備競爭問題，引入三項機制形成策略 `"qaoi_adaptive"`：
1. **QAoI 定義與自適應過時門檻（取代固定 `aoi_max`）**：
   - 在低信心步驟才統計 QAoI；檢查補充畫面是否採用時，不再使用固定的 `200 ms` 硬門檻，而是讓有效門檻隨單向延遲與即時估計排隊時間調整，並依「補充畫面預測正確率 $0.92$ vs. 本地被遮擋正確率 $0.55$」與目標變動率 `p_obstacle_switch`（$0.02/\text{step}$）設定損益平衡年齡上限：
     $$\text{aoi\_thresh}(t) = \text{clip}\big(\text{base\_thresh} + \alpha \cdot \hat{d}_{\text{queue}}(t),\; a_{\min},\; a_{\max}\big)$$
     （其中 $a_{\min}$ 至少需大於單趟傳輸＋單向延遲＋處理時間，避免重現 `exp002` 中 `200 ms` 誤棄正常畫面的退化）。
2. **上行代幣桶節流（Token Bucket Request Shaping）**：
   - 為每台設備配置代幣桶（容量 $B$，依預估可用頻寬由 $\mu_b$ 補充代幣）；只有當設備持有代幣且 `streak >= low_conf_k` 時才發送請求，防止遮擋初期多台設備瞬間同時湧入上行佇列。
3. **近似 Whittle Index 下行排程**：
   - 若設備處於持續遮擋（`streak` 高、表示下一決策步仍高機率產生 query），其邊際資訊價值高於偶發低信心（`~occl` 的 3% 誤報）；結合 `staleness`（距離上次有效畫面時間）與剩餘寬裕時間建立索引：
     $$I_m(r) = \frac{w_{\text{streak}}(r) \cdot \text{staleness}(r)}{1 + \max(0, \text{est\_wait}(r))}$$
     並保留必然超時之過期剔除。

#### 3. 參數掃描與嚴格資料切分
- **獨立調參集（Tuning Set）**：使用 `seed ∈ {100, 101, 102, 103, 104}`，在代表性低／中頻寬情境校正代幣桶 $(B, \mu_b)$ 與自適應門檻係數 $(\text{base\_thresh}, \alpha, a_{\min}, a_{\max})$，避免在測試種子調參。
- **鎖定後測試集（Test Set）**：鎖定最佳參數後，在 `seed ∈ {0, 1, 2, 3, 4}` 上對照：
  - 單設備情境（$M=1$）：對比 `exp002` 的 `ondemand (aoi_max=200ms, 500ms, None)`
  - 多設備情境（$M \in \{2, 4, 8\}$）：對比 `exp003` 的 `fifo`、`urgency`、`freshness`（以及 `exp005` 的 `lyapunov_dpp`）
  - 頻寬 `{2, 5, 10} Mbps`、延遲 `{20, 100} ms`、遺失 `{0.0, 0.05}`

#### 4. 評估指標
- 指標與實驗設計 A 一致：`accuracy`、`qaoi_mean_ms`、`aoi_mean_ms`、`timeout_rate`、`stale_drops`、`wait_mean_ms`、`MB_sent`。
- 另額外記錄**遮擋期間正確率（`acc_occluded`）**與**誤觸發請求比例**（未遮擋卻因 3% 雜訊觸發請求的比例），直接驗證 QAoI 門檻是否精準打在真正被遮擋的查詢需求上。

#### 5. 事先預期與失敗判定
- **事先預期**：
  1. 在單設備與多設備高延遲情境（`delay_ms=100`）下，自適應 `aoi_thresh` 能避免 `exp002` 固定 `200 ms` 的誤棄崩潰，維持高正確率同時在極端過時情境保護下限不低於 `local`（`0.829`）。
  2. 透過代幣桶與 `streak` 加權之近似 Whittle Index，在 $M=8$、2 Mbps 下相較 `freshness` 應進一步壓低 **QAoI（`qaoi_mean_ms`）** 與無效請求數（`MB_sent` 下降），並提升 `acc_occluded`。
- **失敗判定（任一成立即判定本設計未達預期，需回退檢討）**：
  1. 在單設備 2 Mbps / 20 ms 或 100 ms 情境中，`qaoi_adaptive` 發生大量誤棄（`stale_drops` 暴增），導致正確率低於 `exp002` 無門檻 `ondemand`（`0.881` at 20 ms / `0.861` at 100 ms）超過 `0.005`。
  2. 在多設備 $M=8$、2 Mbps 情境下，代幣桶節流造成過度延遲請求，使 `qaoi_mean_ms` 不降反升，或正確率低於 `urgency`（`0.872`）與 `freshness`（`0.873`）。
  3. 調參集選出的代幣桶與門檻係數在 `delay_ms=100` 與 `delay_ms=20` 之間無法泛化（同一組鎖定參數在其中一個延遲條件顯著劣於基準）。
