# 資料來源記錄

本文件記錄研究計畫所使用之公開資料集來源、檔案資訊、授權狀況、處理方式與使用限制。依專案規範，原始大型資料放於 `data/raw/`（已列入 `.gitignore`），不提交至公開版本庫。

---

## WILDTRACK Multi-Camera Person Dataset

### 基本資訊與來源
- **官方網頁**：<https://www.epfl.ch/labs/cvlab/data/data-wildtrack/>
- **引用論文**：Chavdarova et al., *The WILDTRACK Multi-Camera Person Dataset*, arXiv:1707.09299（<https://arxiv.org/pdf/1707.09299.pdf>）
- **壓縮檔名稱**：`Wildtrack_dataset_full.zip`
- **檔案大小**：`6807496358` bytes
- **SHA-256**：`7f630f3adf305d05362379f2603c67b0c6a0b173dcec508020e98a7bde4e4492`
- **本機存放位置**（相對路徑）：`data/raw/wildtrack/extracted/Wildtrack_dataset/`

### 授權條款與使用規範
- **授權條款**：官方網頁與資料集內附之 `README.txt` 均**未寫明授權條款**。
- **使用與散布限制**：影像與標註檔案僅留存於本機使用，**不重新散布**，亦不將任何原始影像或標註檔提交至本公開儲存庫。

### 資料結構摘要
- `Image_subsets/C1` ~ `Image_subsets/C7`（`*.png`）：7 台固定攝影機之去畸變影像，每台 401 張，編號 `00000000` 至 `00002000`（間隔 5）。
- `annotations_positions/*.json`：共 400 個時間點標註檔，編號 `00000000` 至 `00001995`，相鄰標註間隔 0.5 秒（2 fps）。每個 JSON 檔為 `list`，元素包含 `personID`、`positionID` 與 `views`（長度 7，`viewNum` 0..6 對應 `xmin, ymin, xmax, ymax`；該視角不可見時四個座標皆為 `-1`）。
- 地面座標格點：大小 `480 × 1440`、格點間距 `2.5 cm`，官方換算公式為：
  - `X = -3.0 + 0.025 * (ID % 480)`
  - `Y = -9.0 + 0.025 * (ID // 480)`
- `calibrations/`：攝影機外參（`extrinsic`）與內參（`intrinsic_zero`、`intrinsic_original`）校正資料。

### 解壓縮注意事項
- `Wildtrack_dataset_full.zip` 檔案大小超過 4 GB，且壓縮檔內部的索引位移（offset）存在溢位問題，直接以一般 `unzip` 指令解壓縮會報錯。
- 須先修正 ZIP 索引位移後再執行解壓縮，並逐檔驗證 CRC 以確保資料完整。

### 本研究使用時的已知限制
1. **場景差異**：原始資料為戶外行人廣場，並非室內倉庫、產線或智慧場域巡檢環境。
2. **缺少移動視角**：資料集僅有 7 台固定架設攝影機（C1–C7），不包含移動巡檢設備本身的攝影機畫面。
3. **標註長度有限**：僅提供 400 個時間點、約 200 秒的標註（2 fps），時間跨度與動態變化有限。

---

## YOLOX-m 行人偵測模型
- **來源**：<https://github.com/Megvii-BaseDetection/YOLOX/releases/tag/0.1.1rc0>，檔名 `yolox_m.onnx`
- **大小**：`101259744` bytes；**SHA-256**：`21ff6cfdeb53b013bac2249599e55f00bff3cfdfdab37ed7a4620818c1d15b3f`
- **授權**：Apache License 2.0
- **本機存放位置**：`data/raw/models/`（不提交）
