# `tc netem` / `tbf` 網路模擬誤差來源、校正調查與 `setup_netem.sh` 稽核

> 本文件由 AI 代理搜尋整理，數字與內容尚未逐篇核對；引用前請打開原文確認。

本文件整理使用 Linux Traffic Control（`tc` `netem` 與 `tbf`）進行網路模擬量測時常見的誤差來源與正確設定原則（涵蓋 `burst`、`limit`、雙向模擬與 TCP 協定效應），對照檢視本專案 `scripts/netem/setup_netem.sh` 的潛在問題，並調查 7 項公開文獻與工程實務中的最佳化作法，最後提出排序前 2 名且可直接實作的實驗設計（含事先預期與失敗判定）。

---

## 一、`tc netem` / `tbf` 常見誤差來源與正確設定原則

1. **`tbf` `burst`（`buffer`）與 `rate / HZ`、MTU 及硬體卸載（TSO / GSO）**：
   - 依 `tc-tbf(8)` 規範，令牌桶大小 `burst` 必須同時大於單一最大封包（通常為介面 MTU，約 1500 bytes）且滿足 $\text{burst (bytes)} \ge \text{rate (bytes/s)} / \text{HZ}$，否則單一核心時鐘 tick 所累積的令牌會溢位流失，導致實際吞吐量低於設定速率。
   - 反之，若 `burst` 設得過大，當連線處於間歇性傳送（桶內已補滿令牌）時，封包前段會以本機線速立即放行而不必排隊，系統性低估序列化延遲。
   - 若網卡開啟 **TSO（TCP Segmentation Offload）** 或 **GSO（Generic Segmentation Offload）**，Linux 核心會將高達 64 KB 的 super-packet 送入 qdisc 層。`tbf` 與 `netem` 會將整個 super-packet 當成單一單元計算令牌、注入延遲或進行機率性丟包（或觸發核心 `tbf_segment` 切分），造成流量突發或統計失真。測試前應以 `ethtool -K <iface> tso off gso off gro off` 關閉卸載。

2. **`limit` / `latency` 失效與 qdisc 掛載順序**：
   - 依 `tc-tbf(8)` 規格，`tbf` 預設使用內建的 `bfifo` 子佇列，其 `latency` 或 `limit` 參數僅對該預設 `bfifo` 有效；一旦將 `tbf` 底下改掛其他子 qdisc（如 `parent 1:1 ... netem`），`tbf` 的 `limit` / `latency` 即**不再有效**，佇列深度改由子 qdisc（`netem` 預設 `limit 1000` 個封包）控制。
   - 若 `netem` 被掛為 root 而 `tbf` 作為子 qdisc，在未修補核心的環境曾存在 `netem` 未正確同步子 qdisc backlog 統計的缺陷（CVE-2024-56770），在重載 GSO 情境下可能造成提前丟包或傳輸卡死。一般建議由 `htb` 或 `tbf` 負責限速於上層、`netem` 負責延遲與丟包於葉節點，且在 `netem` 上顯式指定與 BDP 相符的 `limit`。此外，`netem` 雖內建 `rate` 參數，但實務與技術文件普遍指出其高負載與高延遲下的平滑度不如 `htb` / `tbf`。

3. **雙向模擬與端點 egress 的 TSQ 交互作用**：
   - `tc qdisc` 僅作用於網卡**出向（egress）**流量。單端設定會使資料去程與 TCP ACK 回程不對稱。
   - 即使兩端都設定 egress，將 `netem` 直接掛在傳送端本機 egress 時，滯留於 qdisc 的封包會直接影響 Linux 核心 **TCP Small Queues（TSQ）** 對 socket 未決位元組數的限制與 pacing 回授。較嚴謹的作法是將 `netem` 設於獨立中間節點（router / bridge / network namespace），或在接收端搭配 `ifb` 將 ingress 流量重導至虛擬介面 egress 進行塑形。

4. **TCP 協定動態與簡化鏈路模型的結構性落差**：
   - **封包標頭開銷**：50,000 bytes 應用層負載切為約 35 個 TCP segment（MSS 約 1448–1460 bytes）時，Ethernet/IP/TCP 標頭（含常見 TCP timestamps 選項約 66 bytes/segment）會額外增加約 2.3 KB（約 +4.6%）的線路上位元組量。
   - **慢啟動與閒置重置**：Linux 預設 `net.ipv4.tcp_slow_start_after_idle = 1`。當請求間隔（如 1000 ms）大於連線 RTO 時，擁塞視窗 `cwnd` 會退回 `initcwnd = 10`（約 14.6 KB），使 50 KB 訊息需要 2 至 3 個 RTT 才能送完，而非單純的序列化時間。
   - **封包級遺失 vs. 訊息級遺失**：`tc netem loss 5%` 作用於單一 IP 封包；對 35 個 segment 的 TCP 訊息而言，至少遺失 1 個 segment 的機率為 $1 - (1 - 0.05)^{35} \approx 83.4\%$，且 TCP 會觸發快重傳或逾時重傳（RTO）而非直接丟棄整筆訊息。

---

## 二、本專案 `scripts/netem/setup_netem.sh` 問題檢查

比對 `scripts/netem/setup_netem.sh`、`scripts/netem/vm_client.py`、`scripts/netem/vm_server.py`、`src/exp004.py` 與 `src/sim.py`，發現以下具體問題與風險：

1. **【確定問題】`tbf` 的 `latency 5000ms` 實際上被子 qdisc `netem` 取代而失效（第 47、51、53 行）**
   - 腳本第 47 行設定 `tbf rate "${BW}mbit" burst 64kbit latency 5000ms`，註解第 46 行預期「給予較大 latency 上限讓佇列累積而不被靜默丟包」；但第 51/53 行緊接著將 `netem` 掛於 `parent 1:1`。
   - 依 `tc-tbf(8)` 手冊，替換內層 qdisc 後 `tbf` 的 `latency 5000ms` **不再生效**，實際佇列上限由 `netem` 預設的 `limit 1000`（1000 個封包）接管，應於 `netem` 指令顯式補上 `limit` 參數。

2. **【確定問題】`burst 64kbit` 在低頻寬（2 Mbps）導致顯著免排隊突發，且未連動核心 `HZ`（第 47 行）**
   - `64kbit` 為 **8,000 bytes**，佔 `FRAME_BYTES = 50,000` bytes（400 kbit）的 **16%**。在 `interval-ms = 1000` 的情境下，兩次請求之間令牌桶已補滿，每個 50 KB 回傳訊息的前 8,000 bytes 可不經速率限制立即釋出，使 2 Mbps 下的理論序列化時間由 `200 ms` 縮短約 **`32 ms`**（5 Mbps 下縮短約 `12.8 ms`、10 Mbps 下約 `6.4 ms`）。但 `src/sim.py` 的 `Link` 模型沒有突發配額（burst = 0），這會造成系統性偏差。
   - 反之，若未來擴展至更高頻寬（例如 $\ge 20\text{ Mbps}$）且 VM 核心為 `CONFIG_HZ = 250`，則 $\text{rate}/\text{HZ} \ge 80\text{ kbit} > 64\text{ kbit}$，該設定又會因低於單 tick 門檻而無法打滿設定頻寬。

3. **【確定問題】未關閉虛擬網卡 TSO / GSO / GRO 卸載**
   - 腳本中完全沒有 `ethtool -K "$IFACE" tso off gso off gro off`。Proxmox KVM 的 `virtio-net` 預設常啟用 TSO/GSO；`vm_server.py` 單次呼叫 `conn.sendall(payload)` 送出 50,000 bytes 時，核心可能以大於 `burst 64kbit`（8 KB）的 GSO super-packet 送入 `tc` 層，扭曲 `netem` 的延遲粒度與封包級丟包行為，或依核心版本依賴 `tbf_segment` 切分。

4. **【結構落差】兩端 egress 套用與 TCP 協定語意未於腳本或對照流程隔離**
   - `setup_netem.sh` 依賴在 VM1 與 VM2 兩端各自套用 egress 規則，會使 `netem` 直接與傳送端本機 TSQ 互動。
   - `vm_client.py` 建立長連線 TCP 並在 `interval-ms = 1000` 之間歇請求下運作，預設受 `tcp_slow_start_after_idle = 1` 與 `initcwnd = 10` 影響；且 `setup_netem.sh` 對 IP 封包注入 `loss 5%` 時，`src/exp004.py` 卻以 `Link` 模型的「整筆 50 KB 訊息 5% 丟失、無重傳」作為預測基準，兩者在 `loss > 0` 時無法直接等價比較。

5. **【次要問題】環境前置檢查與參數防呆不足**
   - `apply` 未驗證 `BW`、`DELAY`、`LOSS` 是否為合法數值範圍；`clear` 僅刪除 `root` qdisc（若後續導入 `ifb` 需同步清除 `ingress` 與 `ifb` 介面）；未在執行時記錄系統 `CONFIG_HZ`、`clocksource` 與既有預設 qdisc（如 `fq_codel`）。

---

## 三、文獻與實務調查：別人怎麼把這件事最佳化

以下整理 7 項實際查證之公開文獻與工程規範：

### 做法 1：依 `rate / HZ` 與 MTU 校正 `tbf burst`、顯式設定 `netem limit` 與確認核心 qdisc 統計修補
- **出處網址**：
  - https://man7.org/linux/man-pages/man8/tc-tbf.8.html
  - https://man7.org/linux/man-pages/man8/tc-netem.8.html
  - https://nvd.nist.gov/vuln/detail/CVE-2024-56770
- **用了什麼資料**：Linux `iproute2` 官方使用手冊（`tc-tbf(8)`、`tc-netem(8)`）與 Linux 核心 `net/sched` 缺陷公告（CVE-2024-56770，涵蓋 `netem` 與子 qdisc 搭配時受 GSO 影響之 backlog 統計異常）；無獨立實測資料集。
- **回報的數字**：`tc-tbf` 規範最小突發須滿足 $\text{burst} \ge \text{rate} / \text{HZ}$（例如 `rate = 10 Mbps`、`HZ = 250` 時最小需 `5,000 bytes`）；`netem` 預設 `limit` 為 `1000` 個封包；至於參數修正前後的端到端延遲誤差實測值：**未確認**。
- **有沒有資料洩漏或評估上的疑慮**：無資料洩漏問題。但評估上有「參數靜默失效」與「核心版本依賴」風險：若未察覺替換子 qdisc 後 `tbf latency` 失效，或核心未修補子 qdisc backlog 統計錯誤，研究人員會誤將內部佇列溢位丟包判讀為網路模擬丟包。
- **能不能用在本專案**：**完全可以且應優先採用**。可直接用於修正 `setup_netem.sh` 的 `burst` 計算與 `netem limit` 顯式設定。

### 做法 2：以 `ethtool` 停用網卡 TSO / GSO / GRO 卸載（對比動態 TSO + `fq` 節流）
- **出處網址**：
  - https://fasterdata.es.net/host-tuning/linux/
  - https://man7.org/linux/man-pages/man8/tc-tbf.8.html
- **用了什麼資料**：ESnet Fasterdata 針對 10G–100G+ 高速資料傳輸節點（DTN）之 Linux 網路堆疊調校實務與測試指引（詳細測試拓撲與硬體規格未於公開摘要列出，細部環境為**部分未確認**），以及 `tc-tbf` 對 MTU 與分段卸載的行為規範。
- **回報的數字**：ESnet Fasterdata 報告在長距離高速路徑採用封包節流（`fq` 搭配動態 TSO 縮放）可降低重傳並提升吞吐量 **2 至 4 倍**；針對「在 2–10 Mbps 下關閉 `tso/gso/gro` 對 `tbf + netem` 延遲誤差之改善毫秒數」：**未確認**。
- **有沒有資料洩漏或評估上的疑慮**：無資料洩漏問題。評估上的權衡在於：關閉 TSO/GSO 會將分段工作移回客體機 CPU，在極高 PPS 或多核競爭時可能增加處理延遲；但若保留 TSO/GSO，super-packet 會使 `tc` 無法以真實 MTU（1500 bytes）粒度進行延遲與隨機丟包。
- **能不能用在本專案**：**完全可以**。本專案測試頻寬僅 2–10 Mbps 且為單一請求連線，關閉 TSO/GSO/GRO 的 CPU 負擔極低，卻能確保 50 KB 訊息被正確拆分為約 35 個標準 MTU 封包進入 `tbf` 與 `netem`。

### 做法 3：量測基準底噪並檢核核心時鐘粒度（`CONFIG_HZ` / `hrtimer`）與虛擬化排程干擾
- **出處網址**：
  - https://inria.hal.science/inria-00425613
  - https://doi.org/10.1109/ICCCN.2011.6005933
- **用了什麼資料**：
  - Nussbaum & Richard（CNS '09，`inria-00425613`）：在實體測試床上比較 Dummynet、NISTNet 與 Linux `tc/NetEm`，掃描不同核心時鐘頻率（`100 Hz`、`250 Hz`、`1000 Hz`）與計時器來源下的封包延遲與吞吐量準確度。
  - Jurgelionis et al.（ICCCN 2011，`10.1109/ICCCN.2011.6005933`）：以受控測試床上的 UDP 與 TCP 串流實證測試 `NetEm` 的延遲、抖動（jitter）、丟包與頻寬控制功能（確切硬體型號與封包數樣本量於摘要未載明，記為**未確認**）。
- **回報的數字**：Nussbaum & Richard 指出在 `100 Hz` 時脈設定 `10 ms` 目標延遲時，NetEm 實際量測延遲在 **`13 ms` 至 `30 ms`** 間波動，且實際延遲呈現系統性高於設定值的偏差；Jurgelionis et al. 報告固定延遲與獨立無關聯丟包接近預期，但實測 jitter 系統性**低於**設定輸入值（具體數值誤差幅度：**未確認**）。
- **有沒有資料洩漏或評估上的疑慮**：評估上常見盲點是僅報告單一平均 RTT 而忽略計時器離散化造成的時間序列鋸齒（sawtooth）波動；此外在 KVM / Proxmox 虛擬機中，宿主機 CPU 超賣造成的 steal time 與中斷合併（interrupt coalescing）會把宿主機排程雜訊誤算成 `netem` 模擬表現。
- **能不能用在本專案**：**完全可以（必要前置校驗）**。在 Proxmox 兩台 VM 上執行 `exp004` 前，應記錄 `CONFIG_HZ`、`CONFIG_HIGH_RES_TIMERS`、`clocksource` 與無 `tc` 基準 `ping` RTT，作為量測底噪扣除或誤差解釋依據。

### 做法 4：容器／CPU 隔離搭配 HTB + NetEm，或改用中間節點／`ifb` 隔離 TSQ 與雙向路徑
- **出處網址**：
  - https://doi.org/10.1145/2413176.2413206
  - https://man7.org/linux/man-pages/man8/tc-netem.8.html
- **用了什麼資料**：Handigol et al.（ACM CoNEXT '12，Mininet-HiFi）以 Linux containers（`cgroups` CPU 隔離 + `veth` + `tc` HTB/TBF/NetEm）對照實體硬體測試床（Core2 1.86 GHz 伺服器與 100 Mbps 實體交換器），驗證多流 TCP Reno、dumbbell 拓撲吞吐量時間序列與 Jain's Fairness Index；並結合 `tc-netem` 對 egress/ingress 與本機堆疊交互的實務架構。
- **回報的數字**：Handigol et al. 在 **100 Mbps** 拓撲下，於啟用 CPU 隔離與 `htb` 塑形後，其吞吐量 CDF 與時間序列密切貼近實體硬體基準（具體百分比誤差數值未於摘要揭露，記為**未確認**）；但擴展至 **1 Gbps** 時因主機 CPU 無法飽和鏈路而產生失真。使用 `ifb` 或中間節點對降低 TSQ 偏差的定量誤差幅度：**未確認**。
- **有沒有資料洩漏或評估上的疑慮**：評估上最大的混淆變因是「未隔離主機/虛擬機資源競爭」——CPU 飢餓會同時拉高延遲與丟包；此外若把 `netem` 直接掛在傳送端 egress，本機 TCP Small Queues（TSQ）會感受到人工延遲後的緩衝回壓，影響多封包突發與 pacing 節奏。
- **能不能用在本專案**：**部分至高度可用**。本專案目前僅為 2–10 Mbps 單連線，不會觸及 1 Gbps CPU 飽和；若 Proxmox 環境方便，可檢驗「兩端 egress 對稱套用」與「單端利用 `ifb` 或獨立 bridge/router VM 集中塑形」之延遲差異，確認 TSQ 影響是否顯著。

### 做法 5：控制 TCP 慢啟動重置（RFC 6928 `initcwnd` 與 `tcp_slow_start_after_idle`）以拆解傳輸層誤差
- **出處網址**：
  - https://www.rfc-editor.org/rfc/rfc6928
  - https://man7.org/linux/man-pages/man8/tc-netem.8.html
- **用了什麼資料**：RFC 6928（Chu et al.）於大型網際網路服務生產流量中評估將 TCP 初始擁塞視窗自 3 個分段提高至 10 個分段（約 14 KB）之連線延遲變化；另結合針對間歇性 API/RPC（如 50 KB 等級負載）與 `net.ipv4.tcp_slow_start_after_idle` 設定之實務基準測試報告。
- **回報的數字**：RFC 6928 大規模部署回報平均連線延遲降低 **3% 至 10%**（最多可省去 3–4 個 RTT，對大於 4 KB 的傳輸尤為明顯）；針對關閉 `tcp_slow_start_after_idle=0` 的微服務突發基準報告顯示，可省去閒置後 2–3 個 RTT 並使 P99 延遲由約 **420 ms 降至約 94 ms**（約 **77.6%** 降幅；惟此 P99 數字來自第三方工程基準而非 RFC 6928 本文，在本專案 50 KB 負載之具體數值仍**未確認**）。
- **有沒有資料洩漏或評估上的疑慮**：**高度評估偏差風險**。若研究目標是驗證「真實系統上使用 Linux 預設 TCP 傳送 50 KB 畫面的實際延遲」，擅自關閉 `tcp_slow_start_after_idle` 或把 `initcwnd` 調高會使測試條件比真實預設環境樂觀（optimistic bias）；但若研究目標是驗證 `src/sim.py` 的純 `Link` 數學模型本身，未拆解慢啟動與封包級重傳就會造成模型誤判。
- **能不能用在本專案**：**完全可以（適合作為診斷對照組）**。應保留 Linux 預設 TCP 作為真實系統基準，同時加測 `tcp_slow_start_after_idle=0`（或 UDP 基準）來量化 TCP 慢啟動對 `exp004` 誤差的貢獻比例。

### 做法 6：以跨演算法複製誤差（Replication Error）與 Bayesian 最佳化自動校準模擬器參數（Pantheon）
- **出處網址**：
  - https://www.usenix.org/conference/atc18/presentation/yan-francis
- **用了什麼資料**：Yan et al.（USENIX ATC '18，Pantheon）採集真實網際網路路徑（包含 AWS 有線路徑如 California–Mexico、Wi-Fi 與行動網路等）上超過 12 種擁塞控制演算法的實測資料（如 3 flows、10 trials 配置），並以 Mahimahi 模擬器參數（速率、固定延遲、DropTail 佇列、i.i.d. 丟包率、抖動開關）進行 Bayesian optimization（Spearmint）。
- **回報的數字**：以「平均吞吐量」與「P95 單向延遲」的平均百分比差異作為複製誤差：有線路徑（AWS California–Mexico）平均複製誤差約 **14.4%**；無線路徑約 **19.1%**；以 $n-1$ 個演算法校準出的模擬器去預測未見過（unseen）的第 $n$ 個演算法時，誤差維持在約 **20%** 以內。
- **有沒有資料洩漏或評估上的疑慮**：**直接揭示資料洩漏防範原則**。若在同一組測試流量上調整模擬器參數後又在同一組流量報告誤差，屬於典型的測試集洩漏與過擬合；Pantheon 藉由 leave-one-scheme-out 驗證模擬器對未見過傳輸策略的泛化能力。
- **能不能用在本專案**：**校準與切分原則完全適用**。若後續依 `exp004` 實測結果回頭修正 `src/sim.py` 的 `Link` 模型（例如加入標頭係數或佇列/慢啟動修正），必須將 Homelab 參數組合明確切分為「校準組」與「保留驗證組」，不可用同一批 CSV 調參又當最終驗證結果。

### 做法 7：以 eBPF + Earliest Departure Time（EDT）取代大量實例化的 `tc netem` 佇列
- **出處網址**：
  - https://arxiv.org/abs/2208.05862
- **用了什麼資料**：Becker et al.（TDIS / IEEE IC2E Workshop 2022，`arXiv:2208.05862`）在大量虛擬節點與 `veth` 介面的邊緣／IoT 測試床上量測傳統 `tc netem` 之濾波器查表與佇列擴展瓶頸，並提出基於 eBPF 與 Linux EDT（Earliest Departure Time）之常數時間查表與時間戳排程架構。
- **回報的數字**：論文報告單一 `NetEm` 濾波器延遲開銷僅約 **0.1 µs**，但當大量節點與規則堆疊時會累積達 **5.7 ms**；至於 eBPF EDT 相對於傳統 `netem` 的詳細 CPU 使用率或吞吐量差距百分比，於摘要中未完整列示（記為**未確認**）。
- **有沒有資料洩漏或評估上的疑慮**：無資料洩漏問題，但評估上須考量實作複雜度與核心版本依賴，且在小規模節點下傳統 `tc` 並無該論文所針對的規則數擴展瓶頸。
- **能不能用在本專案**：**現階段不需要（僅作未來擴展參考）**。`exp004` 目前僅對兩台 VM 的單條瓶頸鏈路掛載單層規則，累積查表開銷極小；僅當未來將 `exp003` 多設備（$M \ge 8$）擴充為大規模容器模擬叢集時才值得評估導入。

---

## 四、最適合本專案的前 2 名方案排序與直接可實作實驗設計

綜合改動成本、對 `exp004` 誤差解釋力與可行性，排序如下：

### 第 1 名：修正 `tc` 參數幾何並停用網卡卸載（整合做法 1 + 做法 2 + 做法 3 基準檢核）
- **入選理由**：直接消除 `setup_netem.sh` 中已確認的三大工程缺陷——(1) TSO/GSO 將 50 KB 訊息合併為 super-packet；(2) `burst 64kbit` 在 2 Mbps 釋放過大免排隊突發，且於高頻寬恐低於 `rate / HZ`；(3) 子 qdisc `netem` 取代 `tbf` 內部 `bfifo` 導致 `latency 5000ms` 失效。修正僅涉及數行指令、無資料洩漏風險，且是後續一切模型比對的前置必要條件。

#### 可直接實作之實驗設計 A（`tc` 與網卡卸載 A/B 校正實驗）
1. **環境前置檢核（VM1 與 VM2 皆執行，紀錄數值不改規則）**：
   - 記錄核心時脈與計時器設定：`grep -E 'CONFIG_HZ=|CONFIG_HIGH_RES_TIMERS' /boot/config-$(uname -r)` 與 `cat /sys/devices/system/clocksource/clocksource0/current_clocksource`。
   - 記錄 `tc` 關閉前之基準底噪：`ping -c 20 <VM2_IP>` 與 `ethtool -k <iface>`。
2. **兩組對照設定**：
   - **對照組（現行腳本）**：維持 TSO/GSO 預設開啟，執行原版 `tbf rate ${BW}mbit burst 64kbit latency 5000ms` + `parent 1:1 netem delay ${DELAY}ms`。
   - **實驗組（校正設定）**：
     - 先在 VM1 與 VM2 停用卸載：`sudo ethtool -K <iface> tso off gso off gro off`（實驗結束後依原 `ethtool -k` 紀錄恢復）。
     - 依實測 `CONFIG_HZ` 計算 `burst`：$\text{burst\_bytes} = \max(1600, \lceil \text{BW\_Mbps} \times 10^6 / 8 / \text{HZ} \rceil)$（例如 `HZ=250` 且 `BW=10 Mbps` 時至少設 `5000b` 或 `6kb`；`BW=2 Mbps` 時設 `1600b` 而非 `64kbit`）。
     - 於 `netem` 顯式設定足夠大的封包佇列上限（如 `limit 5000`），避免預設 `limit 1000` 在長延遲或突發積壓下提前丟包。
3. **執行負載**：先在 `loss=0%`、`delay=20 ms`、`bw ∈ {2, 10} Mbps`、`interval ∈ {1000, 150} ms` 各跑 `vm_client.py --count 30 --warmup 3`，每次結束執行 `tc -s qdisc show dev <iface>` 記錄 `dropped` 與 `overlimits`。
4. **事先的預期**：
   - 實驗組在 `bw=2 Mbps, delay=20 ms, loss=0%, interval=1000 ms` 時，因消除了 `burst 64kbit`（8 KB）免排隊突發（原理論會少約 32 ms），實測平均 RTT 將比對照組更接近「理論傳輸時間 + TCP 標頭開銷（約 +4.6%）+ 雙向延遲」（且高於對照組）；同時因消除 64 KB super-packet 干擾，實驗組的延遲標準差與 P95-P50 離散度預期小於或等於對照組。
   - 在 `loss=0%` 且 `interval=1000 ms` 時，`tc -s qdisc` 的 `dropped` 應為 `0`。
5. **失敗判定**：
   - 若實驗組在 `bw=10 Mbps, loss=0%` 下的有效吞吐量仍低於設定速率超過 **15%**，或 `tc -s qdisc` 出現非預期 `dropped > 0`，判定為受虛擬機 `HZ` / 計時器顆粒度或 Proxmox host vCPU steal time 影響，須先排查宿主機 CPU 綁定（pinning）與時脈來源，暫停以該組 VM 數據驗證 `Link` 模型。
   - 若對照組與實驗組在所有測試點的平均 RTT 與 P95 差距皆小於基準 `ping` 雙向波動且小於 **5 ms**，表示該核心版本已妥善處理 GSO 分段且 `burst 64kbit` 非主導誤差源，應將重心完全轉至第 2 名之 TCP 協定拆解。

---

### 第 2 名：TCP 協定效應拆解與切分校準實驗（整合做法 5 + 做法 6 之保留驗證設計）
- **入選理由**：即使 `tc` 層完全精確，只要應用層採長連線 TCP（`vm_client.py`）對比無狀態訊息模型（`src/sim.py` `Link`），就會因 `tcp_slow_start_after_idle`（間歇請求重置 `cwnd`）與封包級 `loss 5%` 觸發的 TCP 重傳，產生數百毫秒等級的系統性落差。本實驗在不洩漏驗證集的前提下，精準量化「有多少誤差屬於 TCP 行為、而非 `tc` 設定錯誤」。

#### 可直接實作之實驗設計 B（TCP 慢啟動與封包級遺失拆解實驗）
1. **前提**：在第 1 名驗證通過的「實驗組（校正版 `tc` + 關閉卸載）」環境上執行。
2. **三種傳輸狀態對照**：
   - **Mode A（預設 TCP 基線）**：維持兩端 `net.ipv4.tcp_slow_start_after_idle = 1`，直接執行 `vm_client.py`。
   - **Mode B（停用閒置慢啟動）**：兩端暫設 `sudo sysctl -w net.ipv4.tcp_slow_start_after_idle=0`（測完恢復為 `1`），重跑相同參數，隔離 `interval=1000 ms` 觸發 `cwnd` 退回 `initcwnd=10` 的影響。
   - **Mode C（跨端點 / `ifb` 補充檢核，選配）**：針對 `bw=2 Mbps, delay=20 ms, loss=0%, interval=150 ms`，額外比較「兩端 egress 對稱」與「僅單端以 `ifb` 負責雙向塑形」之差異，確認本機 TSQ 是否造成額外偏移。
3. **校準集與保留驗證集切分（防資料洩漏）**：
   - 若後續要評估在 `src/sim.py` 中加入 TCP 標頭比例或協定修正項，**僅能使用 `{bw=2, 10} × {delay=20} × {interval=1000} × {loss=0%}`** 作為校準／診斷組觀察修正量。
   - **嚴格保留 `{bw=5} × {delay=20, 100} × {interval=150} × {loss=5%}`** 作為未見過的驗證組（holdout set），不可用驗證組數據回頭調整修正參數。
4. **事先的預期**：
   - **慢啟動差距**：在 `delay=100 ms, loss=0%, interval=1000 ms` 下，Mode A 因閒置超過 RTO 使 `cwnd` 重置回 `initcwnd=10`（約 14.6 KB），傳完 50 KB 須多經 2 次以上 ACK 往返，預期 Mode A 平均 RTT 會顯著高於 Mode B（差距大於 **1–2 個 RTT，即約 $\ge 200\text{ ms}$**）；而在 `interval=150 ms` 連續請求下，因未觸發閒置重置，Mode A 與 Mode B 差距將大幅收斂。
   - **丟包語意差距**：在 `loss=5%, delay=20 ms, bw=2 Mbps` 下，Mode A 與 Mode B 的 `timed_out` 率皆不會符合 `Link` 模型預測的 ~5% 訊息丟失（預期在 5000 ms 超時上限下 `timed_out` 遠低於 5%），但因約 83.4% 的 50 KB 傳輸至少遭遇 1 次 TCP 封包遺失並引發重傳，實測 **P95 延遲將大幅高於 `Link` 模型預測**。
5. **失敗判定**：
   - 若在 `delay=100 ms, interval=1000 ms, loss=0%` 下，Mode A 與 Mode B 的平均與 P95 延遲差異小於 **20 ms**，表示該核心在 `interval=1000 ms` 下並未觸發 `tcp_slow_start_after_idle`（該假設對本實驗設定不成立），後續分析不需納入閒置慢啟動修正。
   - 若依據校準組推導的「`Link` + 標頭/慢啟動修正」在保留驗證組（`bw=5`、`interval=150 ms`）上的平均相對誤差仍超過 **20%**（參照 Pantheon 跨策略驗證之經驗上界約 14%–20%），判定簡化解析修正不足以泛化至不同頻寬與佇列累積情境，研究結論中應誠實標註 `src/sim.py` 的 `Link` 僅代表無重傳理想訊息模型，不可直接外推為真實 TCP 行為。
