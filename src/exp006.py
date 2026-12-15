"""exp006：用真實畫面（WILDTRACK + YOLOX-m）比較多視角資訊交換策略。

本模組實作實驗 exp006 的完整流程，包含五個核心部分：
1. `detect`：縮放編解碼（640×360 JPEG quality=80）後以 YOLOX-m ONNX 進行行人偵測並快取結果。
2. `geometry`：解析 `rectangles.pom`、以 Normalized DLT 擬合地面與影像框底中點單應矩陣，
   並計算每個 2 m × 2 m 區域內 5×5 站立點裁切至畫面內的人形框。
3. `view_judgement`：依偵測框與遮擋比例計算單一視角對指定區域的「有／無人」判斷與信心分數。
4. `pilot`：僅讀取先導段快取（0–159），決定納入組合、最佳 `(tau, margin)`、合作固定攝影機、
   信心門檻 `theta` 與先導段多數基準，輸出 `results/exp006/params.json`。
5. `run`：讀取 `params.json` 與正式段快取（170–399），執行所有網路條件、做法與隨機種子，
   輸出 `results/exp006/raw.csv` 與 `results/exp006/summary.md`（含移動區塊重抽信賴區間、判定表與遮擋分層）。

注意：`onnxruntime` 僅於 `detect` 子指令函式內動態匯入；鏈路模型與單次模擬皆寫成可獨立測試的純函式。
"""
from __future__ import annotations

import argparse
import csv
import io
import itertools
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

try:
    from src import wildtrack
except ImportError:
    import wildtrack


# ---------------------------------------------------------------------------
# 預設路徑與實驗常數（嚴格對應 experiments/exp006/README.md）
# ---------------------------------------------------------------------------
DEFAULT_ROOT = Path("data/raw/wildtrack/extracted/Wildtrack_dataset")
DEFAULT_MODEL = Path("data/raw/models/yolox_m.onnx")
DEFAULT_PILOT_CACHE = Path("data/raw/wildtrack/exp006_cache.npz")
DEFAULT_FORMAL_CACHE = Path("data/raw/wildtrack/exp006_formal_cache.npz")
DEFAULT_GEOM_CACHE = Path("data/raw/wildtrack/exp006_geometry.npz")
DEFAULT_OUT = Path("results/exp006")

PILOT_START = 0
PILOT_END = 159
FORMAL_START = 170
FORMAL_END = 399

ORIG_W = 1920
ORIG_H = 1080
PROC_W = 640
PROC_H = 360
YOLOX_INPUT_SIZE = 640
JPEG_QUALITY = 80
DET_CONF_THRES = 0.05
NMS_IOU_THRES = 0.45

DT = 0.5                  # WILDTRACK 取樣週期 0.5 秒（2 fps）
PROC_TIME = 0.03          # 本地／遠端辨識時間 30 ms
TIMEOUT = 0.5             # ondemand / stream_wait 等待上限 0.5 秒
REUSE_MAX = 0.5           # ondemand 手上畫面可沿用年齡上限 0.5 秒
FRESH_MAX = 1.0           # stream_fresh 最大可用年齡 1.0 秒
COOLDOWN_STEPS = 2        # ondemand 請求冷卻 2 個週期
LOW_CONF_STREAK = 2       # ondemand 連續低信心 2 個週期才請求
REQ_BYTES = 200           # 請求封包大小（bytes）

PKT_PAYLOAD = 1448        # 每個封包最大酬載（bytes）
PKT_HEADER = 52           # 每個封包標頭（bytes）

STANDING_OFFSETS = (0.2, 0.6, 1.0, 1.4, 1.8)
MIN_VISIBLE_STANDING = 20  # 25 個站立點至少 80%（20 個）落在畫面內
MIN_VISIBLE_VIEWS = 2      # 至少 2 台攝影機看得到才納入
MIN_POS_RATE = 0.20
MAX_POS_RATE = 0.80

TAU_GRID = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7]
MARGIN_GRID = [0.0, 0.25, 0.5]
THETA_GRID = [round(0.05 * i, 2) for i in range(1, 20)]

BWS_MBPS = [0.5, 1.0, 2.0, 5.0, 10.0]
DELAYS_MS = [20.0, 100.0]
LOSSES = [0.0, 0.01, 0.05]
SEEDS = [0, 1, 2, 3, 4]
STRATEGIES = ["local", "stream", "ondemand", "stream_all", "stream_wait", "stream_fresh"]

MBB_BLOCK_LEN = 20
MBB_SAMPLES = 2000
MBB_SEED = 2026

_GEOM_MEMO: dict[Path, dict[str, Any]] = {}


# ---------------------------------------------------------------------------
# 影像縮放、JPEG 壓縮與 YOLOX-m 推論／解碼
# ---------------------------------------------------------------------------
def _lanczos_resample() -> Any:
    """取得 Pillow 的 LANCZOS 重採樣列舉值（相容新舊版本）。"""
    resampling = getattr(Image, "Resampling", Image)
    return resampling.LANCZOS


def _bilinear_resample() -> Any:
    """取得 Pillow 的 BILINEAR 重採樣列舉值（相容新舊版本）。"""
    resampling = getattr(Image, "Resampling", Image)
    return resampling.BILINEAR


def encode_decode_jpeg(
    img: Image.Image,
    width: int = PROC_W,
    height: int = PROC_H,
    quality: int = JPEG_QUALITY,
) -> tuple[Image.Image, int]:
    """轉成 RGB、以 LANCZOS 縮放後做 JPEG 編碼並記錄 bytes，再解碼回 RGB 影像。"""
    rgb = img.convert("RGB")
    if rgb.size != (width, height):
        rgb = rgb.resize((width, height), _lanczos_resample())
    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=quality)
    nbytes = len(buf.getvalue())
    buf.seek(0)
    with Image.open(buf) as dec:
        decoded_rgb = dec.convert("RGB")
    return decoded_rgb, nbytes


def preprocess_yolox(
    img_rgb: Image.Image,
    input_size: int = YOLOX_INPUT_SIZE,
) -> tuple[np.ndarray, float]:
    """YOLOX 官方 0.1.1rc0 前處理：BGR、0–255 float32 不正規化、左上等比貼上填 114。"""
    w, h = img_rgb.size
    r = min(input_size / float(h), input_size / float(w))
    new_w = int(w * r)
    new_h = int(h * r)
    if (new_w, new_h) != (w, h):
        resized = img_rgb.resize((new_w, new_h), _bilinear_resample())
    else:
        resized = img_rgb

    arr_bgr = np.asarray(resized, dtype=np.float32)[:, :, ::-1]
    padded = np.full((input_size, input_size, 3), 114.0, dtype=np.float32)
    padded[:new_h, :new_w, :] = arr_bgr
    blob = np.ascontiguousarray(padded.transpose(2, 0, 1)[None, ...], dtype=np.float32)
    return blob, r


def _nms_xyxy(boxes: np.ndarray, scores: np.ndarray, iou_thres: float) -> np.ndarray:
    """標準貪婪非極大值抑制（NMS），回傳保留的索引陣列。"""
    if len(boxes) == 0:
        return np.zeros((0,), dtype=np.int64)

    x1 = boxes[:, 0]
    y1 = boxes[:, 1]
    x2 = boxes[:, 2]
    y2 = boxes[:, 3]
    areas = np.maximum(0.0, x2 - x1) * np.maximum(0.0, y2 - y1)
    order = scores.argsort()[::-1]

    keep: list[int] = []
    while order.size > 0:
        i = int(order[0])
        keep.append(i)
        if order.size == 1:
            break
        rest = order[1:]
        xx1 = np.maximum(x1[i], x1[rest])
        yy1 = np.maximum(y1[i], y1[rest])
        xx2 = np.minimum(x2[i], x2[rest])
        yy2 = np.minimum(y2[i], y2[rest])
        inter = np.maximum(0.0, xx2 - xx1) * np.maximum(0.0, yy2 - yy1)
        union = areas[i] + areas[rest] - inter
        iou = np.where(union > 0.0, inter / union, 0.0)
        order = rest[iou <= iou_thres]
    return np.asarray(keep, dtype=np.int64)


def _build_yolox_grids(input_size: int = YOLOX_INPUT_SIZE) -> tuple[np.ndarray, np.ndarray]:
    """建立 strides 8 / 16 / 32 的格點座標（先 x 後 y）與對應步距。"""
    grids_list: list[np.ndarray] = []
    strides_list: list[np.ndarray] = []
    for stride in (8, 16, 32):
        gh = input_size // stride
        gw = input_size // stride
        # meshgrid 預設 indexing='xy'：xv 沿列方向變化（先 x）、yv 沿欄方向變化（後 y）
        xv, yv = np.meshgrid(np.arange(gw, dtype=np.float32), np.arange(gh, dtype=np.float32))
        grid = np.stack((xv, yv), axis=2).reshape(-1, 2)
        grids_list.append(grid)
        strides_list.append(np.full((gh * gw, 1), float(stride), dtype=np.float32))
    return np.concatenate(grids_list, axis=0), np.concatenate(strides_list, axis=0)


_YOLOX_GRIDS, _YOLOX_STRIDES = _build_yolox_grids(YOLOX_INPUT_SIZE)


def decode_yolox_output(
    raw_out: np.ndarray,
    scale: float,
    conf_thres: float = DET_CONF_THRES,
    iou_thres: float = NMS_IOU_THRES,
    img_w: int = PROC_W,
    img_h: int = PROC_H,
) -> tuple[np.ndarray, np.ndarray]:
    """解碼 YOLOX (1, 8400, 85) 輸出，篩選 person 類別並回傳正規化座標與分數。"""
    pred = raw_out[0] if raw_out.ndim == 3 else raw_out
    if pred.shape[0] != _YOLOX_GRIDS.shape[0]:
        raise ValueError(f"預期 8400 個 anchor，收到：{pred.shape}")

    # 分數 = obj_conf * person 類別（索引 0，位於欄位 5）
    scores = pred[:, 4] * pred[:, 5]
    mask = scores >= conf_thres
    if not np.any(mask):
        return np.zeros((0, 4), dtype=np.float32), np.zeros((0,), dtype=np.float32)

    pred_sel = pred[mask]
    grids_sel = _YOLOX_GRIDS[mask]
    strides_sel = _YOLOX_STRIDES[mask]
    scores_sel = scores[mask].astype(np.float32)

    xy = (pred_sel[:, :2] + grids_sel) * strides_sel
    wh = np.exp(pred_sel[:, 2:4]) * strides_sel
    x1 = (xy[:, 0] - wh[:, 0] * 0.5) / scale
    y1 = (xy[:, 1] - wh[:, 1] * 0.5) / scale
    x2 = (xy[:, 0] + wh[:, 0] * 0.5) / scale
    y2 = (xy[:, 1] + wh[:, 1] * 0.5) / scale
    boxes_px = np.stack((x1, y1, x2, y2), axis=1).astype(np.float32)

    keep = _nms_xyxy(boxes_px, scores_sel, iou_thres)
    boxes_norm = boxes_px[keep]
    boxes_norm[:, [0, 2]] /= float(img_w)
    boxes_norm[:, [1, 3]] /= float(img_h)
    return boxes_norm, scores_sel[keep]


def run_detect(
    root: Path = DEFAULT_ROOT,
    model_path: Path = DEFAULT_MODEL,
    start: int = PILOT_START,
    end: int = PILOT_END,
    cache_path: Path | None = None,
) -> Path:
    """對指定時間段（含端點）執行縮圖、JPEG 編解碼與 YOLOX-m 偵測，存成 .npz 快取。"""
    if start < 0 or end >= wildtrack.NUM_FRAMES or start > end:
        raise ValueError(f"時間點範圍不合法：start={start}, end={end}（應在 0..{wildtrack.NUM_FRAMES - 1}）")

    if cache_path is None:
        if start == FORMAL_START and end == FORMAL_END:
            cache_path = DEFAULT_FORMAL_CACHE
        elif start == PILOT_START and end == PILOT_END:
            cache_path = DEFAULT_PILOT_CACHE
        else:
            cache_path = Path(f"data/raw/wildtrack/exp006_cache_{start}_{end}.npz")

    # 僅在 detect 內匯入 onnxruntime，避免 pilot / run / 測試相依推論環境
    import onnxruntime as ort

    available = ort.get_available_providers()
    providers = [p for p in ("CUDAExecutionProvider", "CPUExecutionProvider") if p in available]
    if not providers:
        providers = available
    session = ort.InferenceSession(str(model_path), providers=providers)
    input_name = session.get_inputs()[0].name

    num_steps = end - start + 1
    frame_indices = np.arange(start, end + 1, dtype=np.int32)
    frame_bytes = np.zeros((num_steps, wildtrack.NUM_VIEWS), dtype=np.int32)
    det_offsets = np.zeros(num_steps * wildtrack.NUM_VIEWS + 1, dtype=np.int64)
    all_boxes: list[np.ndarray] = []
    all_scores: list[np.ndarray] = []
    total_dets = 0

    for t_idx, k in enumerate(range(start, end + 1)):
        fname = f"{k * 5:08d}.png"
        for v in range(wildtrack.NUM_VIEWS):
            img_path = Path(root) / "Image_subsets" / f"C{v + 1}" / fname
            if not img_path.is_file():
                raise FileNotFoundError(f"找不到影像檔：{img_path}")
            with Image.open(img_path) as raw_img:
                dec_img, nbytes = encode_decode_jpeg(raw_img, PROC_W, PROC_H, JPEG_QUALITY)
            frame_bytes[t_idx, v] = nbytes

            blob, scale = preprocess_yolox(dec_img, YOLOX_INPUT_SIZE)
            raw_out = session.run(None, {input_name: blob})[0]
            boxes, scores = decode_yolox_output(
                raw_out, scale=scale, conf_thres=DET_CONF_THRES, iou_thres=NMS_IOU_THRES
            )
            all_boxes.append(boxes)
            all_scores.append(scores)
            total_dets += len(scores)
            det_offsets[t_idx * wildtrack.NUM_VIEWS + v + 1] = total_dets

        if (t_idx + 1) % 20 == 0 or t_idx + 1 == num_steps:
            print(f"[detect] 已完成 {t_idx + 1}/{num_steps} 步（時間點 {start}–{k}）")

    det_boxes = (
        np.concatenate(all_boxes, axis=0).astype(np.float32)
        if total_dets > 0
        else np.zeros((0, 4), dtype=np.float32)
    )
    det_scores = (
        np.concatenate(all_scores, axis=0).astype(np.float32)
        if total_dets > 0
        else np.zeros((0,), dtype=np.float32)
    )

    cache_path = Path(cache_path)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(
        cache_path,
        start=np.int32(start),
        end=np.int32(end),
        frame_indices=frame_indices,
        frame_bytes=frame_bytes,
        det_offsets=det_offsets,
        det_boxes=det_boxes,
        det_scores=det_scores,
    )
    print(f"[detect] 已儲存快取：{cache_path}（共 {total_dets} 個偵測框）")
    return cache_path


def load_detection_cache(
    cache_path: Path,
    expected_start: int | None = None,
    expected_end: int | None = None,
) -> dict[str, Any]:
    """讀取偵測快取 .npz 並檢查時間區間是否吻合。"""
    path = Path(cache_path)
    if not path.is_file():
        raise FileNotFoundError(f"找不到偵測快取檔：{path}")
    with np.load(path, allow_pickle=False) as z:
        start = int(z["start"])
        end = int(z["end"])
        if expected_start is not None and start != expected_start:
            raise ValueError(f"快取起始步 {start} 與預期 {expected_start} 不符：{path}")
        if expected_end is not None and end != expected_end:
            raise ValueError(f"快取結束步 {end} 與預期 {expected_end} 不符：{path}")
        return {
            "start": start,
            "end": end,
            "frame_indices": z["frame_indices"].astype(np.int32),
            "frame_bytes": z["frame_bytes"].astype(np.int64),
            "det_offsets": z["det_offsets"].astype(np.int64),
            "det_boxes": z["det_boxes"].astype(np.float32),
            "det_scores": z["det_scores"].astype(np.float32),
        }


def get_frame_detections(cache: dict[str, Any], t_idx: int, view: int) -> tuple[np.ndarray, np.ndarray]:
    """從快取取出本地索引 `t_idx`（0..T-1）與視角 `view` 的偵測框與分數。"""
    slot = t_idx * wildtrack.NUM_VIEWS + view
    i0 = int(cache["det_offsets"][slot])
    i1 = int(cache["det_offsets"][slot + 1])
    return cache["det_boxes"][i0:i1], cache["det_scores"][i0:i1]


# ---------------------------------------------------------------------------
# 幾何擬合（rectangles.pom -> DLT 單應矩陣與站立點人形框）
# ---------------------------------------------------------------------------
def standing_points_for_region(region: tuple[float, float, float, float]) -> tuple[np.ndarray, np.ndarray]:
    """取得 2 m × 2 m 區域內 5×5 站立點的地面座標與對應最近的 positionID。"""
    x_min, _, y_min, _ = region
    xys = np.empty((25, 2), dtype=np.float64)
    pids = np.empty((25,), dtype=np.int32)
    idx = 0
    for dx in STANDING_OFFSETS:
        gx = min(wildtrack.GRID_WIDTH - 1, max(0, int(round((x_min + dx - wildtrack.ORIGIN_X) / wildtrack.GRID_STEP_M))))
        for dy in STANDING_OFFSETS:
            gy = min(wildtrack.GRID_HEIGHT - 1, max(0, int(round((y_min + dy - wildtrack.ORIGIN_Y) / wildtrack.GRID_STEP_M))))
            pid = gy * wildtrack.GRID_WIDTH + gx
            pids[idx] = pid
            xys[idx] = wildtrack.position_to_xy(pid)
            idx += 1
    return xys, pids


def _hartley_norm_matrix(pts: np.ndarray) -> np.ndarray:
    """計算 Hartley 正規化矩陣（平移至質心並縮放至平均距離 sqrt(2)）。"""
    mean = pts.mean(axis=0)
    centered = pts - mean
    rms = float(np.sqrt(np.mean(np.sum(centered ** 2, axis=1))))
    scale = math.sqrt(2.0) / rms if rms > 1e-12 else 1.0
    return np.array(
        [
            [scale, 0.0, -scale * mean[0]],
            [0.0, scale, -scale * mean[1]],
            [0.0, 0.0, 1.0],
        ],
        dtype=np.float64,
    )


def fit_dlt_homography(xy: np.ndarray, uv: np.ndarray) -> np.ndarray:
    """以 Normalized DLT 擬合平面單應矩陣 H（地面 (X,Y) -> 正規化影像 (u,v)）。"""
    if len(xy) < 4:
        raise ValueError(f"DLT 擬合至少需要 4 組點對，僅收到 {len(xy)} 組")

    xy = np.asarray(xy, dtype=np.float64)
    uv = np.asarray(uv, dtype=np.float64)
    t_xy = _hartley_norm_matrix(xy)
    t_uv = _hartley_norm_matrix(uv)

    xy_h = np.column_stack((xy, np.ones(len(xy), dtype=np.float64))) @ t_xy.T
    uv_h = np.column_stack((uv, np.ones(len(uv), dtype=np.float64))) @ t_uv.T

    # 逐塊累積 A^T A（9×9），避免數十萬點對直接建構大矩陣造成記憶體峰值
    ata = np.zeros((9, 9), dtype=np.float64)
    chunk = 50_000
    for s in range(0, len(xy), chunk):
        e = min(len(xy), s + chunk)
        X = xy_h[s:e, 0]
        Y = xy_h[s:e, 1]
        u = uv_h[s:e, 0]
        v = uv_h[s:e, 1]
        ones = np.ones(e - s, dtype=np.float64)
        zeros = np.zeros(e - s, dtype=np.float64)

        row1 = np.column_stack((-X, -Y, -ones, zeros, zeros, zeros, u * X, u * Y, u))
        row2 = np.column_stack((zeros, zeros, zeros, -X, -Y, -ones, v * X, v * Y, v))
        ata += row1.T @ row1 + row2.T @ row2

    _, eigvecs = np.linalg.eigh(ata)
    h_norm = eigvecs[:, 0].reshape(3, 3)
    h = np.linalg.inv(t_uv) @ h_norm @ t_xy
    if abs(h[2, 2]) > 1e-12:
        h = h / h[2, 2]
    return h


def project_points(H: np.ndarray, pts: np.ndarray) -> np.ndarray:
    """以單應矩陣 H 將 N×2 點轉換至目標平面座標；分母趨近零時回傳 NaN。"""
    if len(pts) == 0:
        return np.zeros((0, 2), dtype=np.float64)
    pts_arr = np.asarray(pts, dtype=np.float64)
    homo = pts_arr @ H[:, :2].T + H[:, 2]
    denom = homo[:, 2:3]
    valid = np.abs(denom[:, 0]) > 1e-9
    out = np.full((len(pts_arr), 2), np.nan, dtype=np.float64)
    out[valid] = homo[valid, :2] / denom[valid]
    return out


def parse_pom_and_fit_geometry(root: Path = DEFAULT_ROOT) -> dict[str, Any]:
    """解析 rectangles.pom、擬合 7 台攝影機單應矩陣並擷取所有區域站立點人形框。"""
    pom_path = Path(root) / "rectangles.pom"
    if not pom_path.is_file():
        raise FileNotFoundError(f"找不到 rectangles.pom：{pom_path}")

    regions = wildtrack._grid_regions(wildtrack.REGION_SIZE_M)
    n_regions = len(regions)
    sp_boxes = np.zeros((n_regions, 25, wildtrack.NUM_VIEWS, 4), dtype=np.float32)
    sp_visible = np.zeros((n_regions, 25, wildtrack.NUM_VIEWS), dtype=bool)

    # 建立 standing positionID -> 清單 (region_idx, sp_idx)，因相鄰區域不重疊且僅 2700 點
    pid_to_slots: dict[int, list[tuple[int, int]]] = {}
    for r_idx, reg in enumerate(regions):
        _, pids = standing_points_for_region(reg)
        for sp_idx, pid in enumerate(pids):
            pid_to_slots.setdefault(int(pid), []).append((r_idx, sp_idx))

    fit_xy: list[list[tuple[float, float]]] = [[] for _ in range(wildtrack.NUM_VIEWS)]
    fit_uv: list[list[tuple[float, float]]] = [[] for _ in range(wildtrack.NUM_VIEWS)]

    with pom_path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            parts = line.strip().split()
            if len(parts) < 4 or parts[0] != "RECTANGLE":
                continue
            v = int(parts[1])
            if v < 0 or v >= wildtrack.NUM_VIEWS:
                continue
            pid = int(parts[2])
            if parts[3] == "notvisible":
                continue
            if len(parts) < 7:
                continue

            xmin = float(parts[3])
            ymin = float(parts[4])
            xmax = float(parts[5])
            ymax = float(parts[6])

            # 擬合時排除碰到畫面邊緣（0 或 1919/1920、1079/1080）與退化的框
            if (
                xmax > xmin
                and ymax > ymin
                and xmin > 0.0
                and ymin > 0.0
                and xmax < (ORIG_W - 1)
                and ymax < (ORIG_H - 1)
            ):
                gx, gy = wildtrack.position_to_xy(pid)
                fit_xy[v].append((gx, gy))
                fit_uv[v].append((((xmin + xmax) * 0.5) / ORIG_W, ymax / ORIG_H))

            # 若屬於任一區域的 5×5 站立點，將人形框裁切至畫面內 [0, 1] 並記錄
            slots = pid_to_slots.get(pid)
            if slots is not None:
                nx1 = max(0.0, min(1.0, xmin / ORIG_W))
                ny1 = max(0.0, min(1.0, ymin / ORIG_H))
                nx2 = max(0.0, min(1.0, xmax / ORIG_W))
                ny2 = max(0.0, min(1.0, ymax / ORIG_H))
                if nx2 > nx1 and ny2 > ny1:
                    for r_idx, sp_idx in slots:
                        sp_boxes[r_idx, sp_idx, v] = (nx1, ny1, nx2, ny2)
                        sp_visible[r_idx, sp_idx, v] = True

    H_all = np.zeros((wildtrack.NUM_VIEWS, 3, 3), dtype=np.float64)
    H_inv_all = np.zeros((wildtrack.NUM_VIEWS, 3, 3), dtype=np.float64)
    fit_counts = np.zeros(wildtrack.NUM_VIEWS, dtype=np.int64)
    fit_errors_m = np.zeros(wildtrack.NUM_VIEWS, dtype=np.float64)

    for v in range(wildtrack.NUM_VIEWS):
        xy_arr = np.asarray(fit_xy[v], dtype=np.float64)
        uv_arr = np.asarray(fit_uv[v], dtype=np.float64)
        H_v = fit_dlt_homography(xy_arr, uv_arr)
        H_inv_v = np.linalg.inv(H_v)
        H_all[v] = H_v
        H_inv_all[v] = H_inv_v
        fit_counts[v] = len(xy_arr)

        # 記錄逆投影地面誤差（公尺）作為幾何健檢參考
        xy_rec = project_points(H_inv_v, uv_arr)
        dists = np.linalg.norm(xy_rec - xy_arr, axis=1)
        fit_errors_m[v] = float(np.nanmean(dists))

    return {
        "regions": np.asarray(regions, dtype=np.float64),
        "H": H_all,
        "H_inv": H_inv_all,
        "sp_boxes": sp_boxes,
        "sp_visible": sp_visible,
        "fit_counts": fit_counts,
        "fit_errors_m": fit_errors_m,
    }


def build_or_load_geometry(
    root: Path = DEFAULT_ROOT,
    geom_cache: Path = DEFAULT_GEOM_CACHE,
    force: bool = False,
) -> dict[str, Any]:
    """載入或建立並快取幾何單應矩陣與站立點框資訊。"""
    cache_path = Path(geom_cache).resolve()
    if not force and cache_path in _GEOM_MEMO:
        return _GEOM_MEMO[cache_path]

    if not force and cache_path.is_file():
        with np.load(cache_path, allow_pickle=False) as z:
            geom = {
                "regions": z["regions"].astype(np.float64),
                "H": z["H"].astype(np.float64),
                "H_inv": z["H_inv"].astype(np.float64),
                "sp_boxes": z["sp_boxes"].astype(np.float32),
                "sp_visible": z["sp_visible"].astype(bool),
                "fit_counts": z["fit_counts"].astype(np.int64),
                "fit_errors_m": z["fit_errors_m"].astype(np.float64),
            }
        _GEOM_MEMO[cache_path] = geom
        return geom

    geom = parse_pom_and_fit_geometry(root=root)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(cache_path, **geom)
    _GEOM_MEMO[cache_path] = geom
    print(f"[geometry] 已建立並快取幾何資料：{cache_path}")
    return geom


# ---------------------------------------------------------------------------
# 單一視角判斷：view_judgement(dets, cell, view, tau, margin) -> (pred, conf)
# ---------------------------------------------------------------------------
def _unpack_dets(dets: Any) -> tuple[np.ndarray, np.ndarray]:
    """將多種偵測輸入格式統一為 `(boxes (N,4), scores (N,))`。"""
    if isinstance(dets, tuple) and len(dets) == 2:
        boxes = np.asarray(dets[0], dtype=np.float32).reshape(-1, 4)
        scores = np.asarray(dets[1], dtype=np.float32).reshape(-1)
        return boxes, scores
    if isinstance(dets, np.ndarray):
        arr = dets.astype(np.float32)
        if arr.size == 0:
            return np.zeros((0, 4), dtype=np.float32), np.zeros((0,), dtype=np.float32)
        return arr[:, :4], arr[:, 4]
    if isinstance(dets, list):
        if not dets:
            return np.zeros((0, 4), dtype=np.float32), np.zeros((0,), dtype=np.float32)
        if isinstance(dets[0], dict):
            boxes = np.asarray(
                [[d["xmin"], d["ymin"], d["xmax"], d["ymax"]] for d in dets],
                dtype=np.float32,
            )
            scores = np.asarray([d["score"] for d in dets], dtype=np.float32)
            return boxes, scores
        arr = np.asarray(dets, dtype=np.float32)
        return arr[:, :4], arr[:, 4]
    raise TypeError(f"不支援的 dets 格式：{type(dets).__name__}")


def _resolve_cell_index(
    cell: int | np.integer | tuple[float, float, float, float] | list[float],
    regions: np.ndarray,
) -> tuple[int, tuple[float, float, float, float]]:
    """將區域索引或 `(x_min, x_max, y_min, y_max)` 解析為區域編號與邊界。"""
    if isinstance(cell, (int, np.integer)) and not isinstance(cell, bool):
        idx = int(cell)
        r = regions[idx]
        return idx, (float(r[0]), float(r[1]), float(r[2]), float(r[3]))
    bounds = tuple(float(v) for v in cell)
    if len(bounds) != 4:
        raise ValueError(f"cell 必須為區域索引或 4 元組，收到：{cell}")
    diffs = np.max(np.abs(regions - np.asarray(bounds, dtype=np.float64)), axis=1)
    idx = int(np.argmin(diffs))
    if diffs[idx] > 1e-6:
        raise ValueError(f"找不到對應的 2 m 區域：{bounds}")
    return idx, (bounds[0], bounds[1], bounds[2], bounds[3])


def _judge_from_projected(
    boxes: np.ndarray,
    scores: np.ndarray,
    ground_xy: np.ndarray,
    bounds: tuple[float, float, float, float],
    sp_boxes_cv: np.ndarray,
    sp_vis_cv: np.ndarray,
    tau: float,
    margin: float,
) -> tuple[bool, float]:
    """由已換算地面座標的偵測結果計算單視角判斷 `(pred, conf)`。"""
    x_min, x_max, y_min, y_max = bounds
    if len(scores) > 0:
        in_region = (
            (ground_xy[:, 0] >= x_min - margin)
            & (ground_xy[:, 0] < x_max + margin)
            & (ground_xy[:, 1] >= y_min - margin)
            & (ground_xy[:, 1] < y_max + margin)
        )
        s = float(np.max(scores[in_region])) if np.any(in_region) else 0.0
    else:
        in_region = np.zeros((0,), dtype=bool)
        s = 0.0

    if s >= tau:
        return True, s

    # 計算 25 個站立點被較近（框底較低，即 det_y2 > sp_y2）非本區高分偵測框遮擋之比例
    if len(scores) > 0:
        occ_mask = (scores >= tau) & (~in_region)
        occ_boxes = boxes[occ_mask]
    else:
        occ_boxes = np.zeros((0, 4), dtype=np.float32)

    if len(occ_boxes) == 0:
        # 無任何潛在遮擋框時，畫面內站立點遮擋為 0，畫面外為 1
        occ_ratio = float(np.mean(~sp_vis_cv))
        conf = float(min(1.0 - s, 1.0 - occ_ratio))
        return False, conf

    # 快速外包框過濾：若沒有遮擋框與整個站立點群重疊，可直接略過逐點聯集計算
    vis_boxes = sp_boxes_cv[sp_vis_cv]
    if len(vis_boxes) == 0:
        occ_ratio = 1.0
        return False, float(min(1.0 - s, 1.0 - occ_ratio))

    grp_x1 = float(np.min(vis_boxes[:, 0]))
    grp_y1 = float(np.min(vis_boxes[:, 1]))
    grp_x2 = float(np.max(vis_boxes[:, 2]))
    grp_y2 = float(np.max(vis_boxes[:, 3]))
    grp_min_sp_y2 = float(np.min(vis_boxes[:, 3]))
    cand_mask = (
        (occ_boxes[:, 3] > grp_min_sp_y2)
        & (occ_boxes[:, 2] > grp_x1)
        & (occ_boxes[:, 0] < grp_x2)
        & (occ_boxes[:, 3] > grp_y1)
        & (occ_boxes[:, 1] < grp_y2)
    )
    cand_boxes = occ_boxes[cand_mask]
    if len(cand_boxes) == 0:
        occ_ratio = float(np.mean(~sp_vis_cv))
        conf = float(min(1.0 - s, 1.0 - occ_ratio))
        return False, conf

    occ_sum = 0.0
    for sp_idx in range(25):
        if not sp_vis_cv[sp_idx]:
            occ_sum += 1.0
            continue
        sx1, sy1, sx2, sy2 = (
            float(sp_boxes_cv[sp_idx, 0]),
            float(sp_boxes_cv[sp_idx, 1]),
            float(sp_boxes_cv[sp_idx, 2]),
            float(sp_boxes_cv[sp_idx, 3]),
        )
        sp_area = (sx2 - sx1) * (sy2 - sy1)
        if sp_area <= 0.0:
            occ_sum += 1.0
            continue

        clipped: list[tuple[float, float, float, float]] = []
        for j in range(len(cand_boxes)):
            dy2 = float(cand_boxes[j, 3])
            if dy2 <= sy2:
                continue
            ix1 = max(sx1, float(cand_boxes[j, 0]))
            iy1 = max(sy1, float(cand_boxes[j, 1]))
            ix2 = min(sx2, float(cand_boxes[j, 2]))
            iy2 = min(sy2, dy2)
            if ix2 > ix1 and iy2 > iy1:
                clipped.append((ix1, iy1, ix2, iy2))

        if clipped:
            union_area = wildtrack._rect_union_area(clipped)
            occ_sum += min(1.0, union_area / sp_area)

    occ_ratio = occ_sum / 25.0
    conf = float(min(1.0 - s, 1.0 - occ_ratio))
    return False, conf


def view_judgement(
    dets: Any,
    cell: int | np.integer | tuple[float, float, float, float] | list[float],
    view: int,
    tau: float,
    margin: float,
    geom: dict[str, Any] | None = None,
) -> tuple[bool, float]:
    """單一視角對指定 2 m 區域的判斷：回傳 `(有沒有人, 信心)`。"""
    if geom is None:
        geom = build_or_load_geometry()
    boxes, scores = _unpack_dets(dets)
    cell_idx, bounds = _resolve_cell_index(cell, geom["regions"])
    v = int(view)

    if len(boxes) > 0:
        bottom_uv = np.column_stack(((boxes[:, 0] + boxes[:, 2]) * 0.5, boxes[:, 3]))
        ground_xy = project_points(geom["H_inv"][v], bottom_uv)
    else:
        ground_xy = np.zeros((0, 2), dtype=np.float64)

    return _judge_from_projected(
        boxes=boxes,
        scores=scores,
        ground_xy=ground_xy,
        bounds=bounds,
        sp_boxes_cv=geom["sp_boxes"][cell_idx, :, v],
        sp_vis_cv=geom["sp_visible"][cell_idx, :, v],
        tau=tau,
        margin=margin,
    )


def precompute_judgement_tables(
    cache: dict[str, Any],
    geom: dict[str, Any],
    cell_views: dict[int, list[int]],
    tau: float,
    margin: float,
) -> tuple[np.ndarray, np.ndarray]:
    """預先計算快取中各時間步 × 納入區域 × 7 視角的判斷與信心表，加速模擬。"""
    num_steps = int(cache["end"]) - int(cache["start"]) + 1
    num_regions = len(geom["regions"])
    preds = np.zeros((num_steps, num_regions, wildtrack.NUM_VIEWS), dtype=bool)
    confs = np.zeros((num_steps, num_regions, wildtrack.NUM_VIEWS), dtype=np.float32)

    regions = geom["regions"]
    H_inv = geom["H_inv"]
    sp_boxes = geom["sp_boxes"]
    sp_visible = geom["sp_visible"]

    # 依視角整理需要預先計算的區域，每個 (t, v) 只做一次單應逆投影
    view_to_cells: dict[int, list[int]] = {v: [] for v in range(wildtrack.NUM_VIEWS)}
    for r_idx, views in cell_views.items():
        for v in views:
            view_to_cells[v].append(r_idx)

    for v, r_list in view_to_cells.items():
        if not r_list:
            continue
        H_inv_v = H_inv[v]
        for t_idx in range(num_steps):
            boxes, scores = get_frame_detections(cache, t_idx, v)
            if len(boxes) > 0:
                bottom_uv = np.column_stack(((boxes[:, 0] + boxes[:, 2]) * 0.5, boxes[:, 3]))
                ground_xy = project_points(H_inv_v, bottom_uv)
            else:
                ground_xy = np.zeros((0, 2), dtype=np.float64)

            for r_idx in r_list:
                r = regions[r_idx]
                bounds = (float(r[0]), float(r[1]), float(r[2]), float(r[3]))
                p, c = _judge_from_projected(
                    boxes=boxes,
                    scores=scores,
                    ground_xy=ground_xy,
                    bounds=bounds,
                    sp_boxes_cv=sp_boxes[r_idx, :, v],
                    sp_vis_cv=sp_visible[r_idx, :, v],
                    tau=tau,
                    margin=margin,
                )
                preds[t_idx, r_idx, v] = p
                confs[t_idx, r_idx, v] = c

    return preds, confs


# ---------------------------------------------------------------------------
# 封包化 FIFO 鏈路與單次模擬（可獨立測試）
# ---------------------------------------------------------------------------
class PacketLink:
    """封包化 FIFO 瓶頸鏈路（含封包標頭與逐輪重送，未模擬 TCP 壅塞控制）。"""

    def __init__(
        self,
        bandwidth_mbps: float,
        delay_ms: float,
        loss: float,
        rng: np.random.Generator | None = None,
    ) -> None:
        if bandwidth_mbps <= 0.0:
            raise ValueError(f"頻寬必須大於 0：{bandwidth_mbps}")
        if delay_ms < 0.0:
            raise ValueError(f"延遲不可為負：{delay_ms}")
        if not (0.0 <= loss < 1.0):
            raise ValueError(f"遺失率必須在 [0, 1) 之間：{loss}")

        self.bandwidth_mbps = float(bandwidth_mbps)
        self.delay_s = float(delay_ms) / 1000.0
        self.loss = float(loss)
        self.bw_Bps = self.bandwidth_mbps * 1e6 / 8.0
        self.rng = rng if rng is not None else np.random.default_rng(0)
        self.busy_until = 0.0
        self.bytes = 0

    @staticmethod
    def packetize(nbytes: int) -> list[int]:
        """將訊息切成最多 1448 bytes 的封包，每個加上 52 bytes 標頭。"""
        if nbytes <= 0:
            return []
        full, rem = divmod(int(nbytes), PKT_PAYLOAD)
        pkts = [PKT_PAYLOAD + PKT_HEADER] * full
        if rem > 0:
            pkts.append(rem + PKT_HEADER)
        return pkts

    def send(self, t_send: float, nbytes: int) -> float:
        """排程傳送一則訊息，回傳所有封包都送達的時間。"""
        pkts = self.packetize(nbytes)
        if not pkts:
            return float(t_send) + self.delay_s

        t_cur = max(float(t_send), self.busy_until)
        remaining = pkts

        while True:
            round_bytes = sum(remaining)
            self.bytes += round_bytes
            round_end = t_cur + round_bytes / self.bw_Bps

            if self.loss > 0.0:
                draws = self.rng.random(len(remaining))
                lost = [sz for sz, d in zip(remaining, draws) if d < self.loss]
            else:
                lost = []

            if not lost:
                self.busy_until = round_end
                return round_end + self.delay_s

            # 遺失的封包於本輪結束後再等一個 RTT（2 * delay）才重送
            remaining = lost
            t_cur = round_end + 2.0 * self.delay_s


def _cap_index_at(t_arr: float, start_idx: int, end_idx: int) -> int:
    """依抵達時間計算固定攝影機當時最新已擷取的畫面索引（不超過 end_idx）。"""
    k = int(math.floor((t_arr + 1e-12) / DT))
    return min(end_idx, max(start_idx, k))


def simulate_single_run(
    strategy: str,
    local_pred: np.ndarray,
    local_conf: np.ndarray,
    remote_pred: np.ndarray,
    remote_conf: np.ndarray,
    frame_bytes: np.ndarray,
    truth: np.ndarray,
    bandwidth_mbps: float,
    delay_ms: float,
    loss: float,
    theta: float,
    start_idx: int,
    seed: int = 0,
) -> dict[str, Any]:
    """對單一組合與單一網路設定執行一次離散步模擬。

    參數形狀說明：
    - `local_pred`, `local_conf`, `truth`：長度 `T`
    - 單一固定攝影機做法（`local`, `stream`, `ondemand`, `stream_wait`, `stream_fresh`）：
      `remote_pred`, `remote_conf`, `frame_bytes` 可為 `(T,)` 或 `(T, 1)`
    - `stream_all`：`remote_pred`, `remote_conf`, `frame_bytes` 為 `(T, K_fixed)`，
      依欄順序（對應攝影機編號由小到大）共用同一條下行鏈路傳送。
    """
    if strategy not in STRATEGIES:
        raise ValueError(f"未知的策略：{strategy}")

    T = len(truth)
    end_idx = start_idx + T - 1

    # 統一為 2D 方便共用索引
    rp_2d = remote_pred[:, None] if remote_pred.ndim == 1 else remote_pred
    rc_2d = remote_conf[:, None] if remote_conf.ndim == 1 else remote_conf
    fb_2d = frame_bytes[:, None] if frame_bytes.ndim == 1 else frame_bytes
    n_fixed = rp_2d.shape[1]

    dl_rng = np.random.default_rng(seed * 2 + 1)
    ul_rng = np.random.default_rng(seed * 2 + 2)
    downlink = PacketLink(bandwidth_mbps, delay_ms, loss, rng=dl_rng)
    uplink = PacketLink(bandwidth_mbps, delay_ms, loss, rng=ul_rng)

    preds = np.empty(T, dtype=bool)
    latencies = np.empty(T, dtype=np.float64)
    decision_aois: list[float] = []
    moment_aois: list[float] = []
    requests = 0
    timeouts = 0

    if strategy == "local":
        preds[:] = local_pred
        latencies[:] = PROC_TIME

    elif strategy in ("stream", "stream_wait", "stream_fresh"):
        arrivals = np.empty(T, dtype=np.float64)
        for t in range(T):
            k = start_idx + t
            arrivals[t] = downlink.send(k * DT, int(fb_2d[t, 0]))

        scan_now = 0
        newest_now = -1
        scan_proc = 0
        newest_proc = -1
        scan_wait = 0
        newest_wait = -1

        for t in range(T):
            k = start_idx + t
            now = k * DT
            t_local_done = now + PROC_TIME

            while scan_now <= t and arrivals[scan_now] <= now:
                newest_now = scan_now
                scan_now += 1
            if newest_now >= 0:
                moment_aois.append(now - (start_idx + newest_now) * DT)

            while scan_proc <= t and arrivals[scan_proc] <= t_local_done:
                newest_proc = scan_proc
                scan_proc += 1

            lp = bool(local_pred[t])
            lc = float(local_conf[t])
            if lc >= theta:
                preds[t] = lp
                latencies[t] = PROC_TIME
                continue

            if strategy == "stream":
                if newest_proc >= 0:
                    rp = bool(rp_2d[newest_proc, 0])
                    rc = float(rc_2d[newest_proc, 0])
                    preds[t] = rp if rc >= lc else lp
                    latencies[t] = 2.0 * PROC_TIME
                    comp_t = now + 2.0 * PROC_TIME
                    decision_aois.append(comp_t - (start_idx + newest_proc) * DT)
                else:
                    preds[t] = lp
                    latencies[t] = PROC_TIME

            elif strategy == "stream_fresh":
                if newest_proc >= 0 and (now - (start_idx + newest_proc) * DT) <= FRESH_MAX:
                    rp = bool(rp_2d[newest_proc, 0])
                    rc = float(rc_2d[newest_proc, 0])
                    preds[t] = rp if rc >= lc else lp
                    latencies[t] = 2.0 * PROC_TIME
                    comp_t = now + 2.0 * PROC_TIME
                    decision_aois.append(comp_t - (start_idx + newest_proc) * DT)
                else:
                    preds[t] = lp
                    latencies[t] = PROC_TIME

            else:  # stream_wait
                arr_k = float(arrivals[t])
                deadline = now + TIMEOUT
                if arr_k <= t_local_done:
                    rp = bool(rp_2d[t, 0])
                    rc = float(rc_2d[t, 0])
                    preds[t] = rp if rc >= lc else lp
                    latencies[t] = 2.0 * PROC_TIME
                    decision_aois.append((now + 2.0 * PROC_TIME) - now)
                elif arr_k <= deadline:
                    rp = bool(rp_2d[t, 0])
                    rc = float(rc_2d[t, 0])
                    preds[t] = rp if rc >= lc else lp
                    comp_t = arr_k + PROC_TIME
                    latencies[t] = comp_t - now
                    decision_aois.append(comp_t - now)
                else:
                    # 超過 now + 0.5 仍未等到第 k 步畫面，改用截至 now + 0.5 已抵達的最新畫面
                    while scan_wait <= t and arrivals[scan_wait] <= deadline:
                        newest_wait = scan_wait
                        scan_wait += 1
                    if newest_wait >= 0:
                        rp = bool(rp_2d[newest_wait, 0])
                        rc = float(rc_2d[newest_wait, 0])
                        preds[t] = rp if rc >= lc else lp
                        comp_t = deadline + PROC_TIME
                        latencies[t] = comp_t - now
                        decision_aois.append(comp_t - (start_idx + newest_wait) * DT)
                    else:
                        preds[t] = lp
                        latencies[t] = TIMEOUT

    elif strategy == "stream_all":
        arrivals_all = np.empty((T, n_fixed), dtype=np.float64)
        for t in range(T):
            k = start_idx + t
            t_send = k * DT
            for c in range(n_fixed):
                arrivals_all[t, c] = downlink.send(t_send, int(fb_2d[t, c]))

        scan_now = np.zeros(n_fixed, dtype=np.int64)
        newest_now = np.full(n_fixed, -1, dtype=np.int64)
        scan_proc = np.zeros(n_fixed, dtype=np.int64)
        newest_proc = np.full(n_fixed, -1, dtype=np.int64)

        for t in range(T):
            k = start_idx + t
            now = k * DT
            t_local_done = now + PROC_TIME

            best_now_t = -1
            for c in range(n_fixed):
                while scan_now[c] <= t and arrivals_all[scan_now[c], c] <= now:
                    newest_now[c] = scan_now[c]
                    scan_now[c] += 1
                if newest_now[c] > best_now_t:
                    best_now_t = int(newest_now[c])
            if best_now_t >= 0:
                moment_aois.append(now - (start_idx + best_now_t) * DT)

            for c in range(n_fixed):
                while scan_proc[c] <= t and arrivals_all[scan_proc[c], c] <= t_local_done:
                    newest_proc[c] = scan_proc[c]
                    scan_proc[c] += 1

            lp = bool(local_pred[t])
            lc = float(local_conf[t])
            if lc >= theta:
                preds[t] = lp
                latencies[t] = PROC_TIME
                continue

            best_c = -1
            best_rc = -1.0
            for c in range(n_fixed):
                j_t = int(newest_proc[c])
                if j_t >= 0:
                    rc = float(rc_2d[j_t, c])
                    if rc > best_rc:
                        best_rc = rc
                        best_c = c

            if best_c >= 0:
                j_t = int(newest_proc[best_c])
                rp = bool(rp_2d[j_t, best_c])
                preds[t] = rp if best_rc >= lc else lp
                comp_t = now + 2.0 * PROC_TIME
                latencies[t] = 2.0 * PROC_TIME
                decision_aois.append(comp_t - (start_idx + j_t) * DT)
            else:
                preds[t] = lp
                latencies[t] = PROC_TIME

    elif strategy == "ondemand":
        # 依序記錄已送出之遠端畫面 (cap_k, arr_time)；因鏈路 FIFO，arr_time 單調遞增
        sent_frames: list[tuple[int, float]] = []
        scan_now = 0
        newest_now_cap = -1
        scan_proc = 0
        held_frame: tuple[int, float] | None = None
        streak = 0
        last_req_k = -10**9

        for t in range(T):
            k = start_idx + t
            now = k * DT
            t_local_done = now + PROC_TIME

            while scan_now < len(sent_frames) and sent_frames[scan_now][1] <= now:
                newest_now_cap = sent_frames[scan_now][0]
                scan_now += 1
            if newest_now_cap >= 0:
                moment_aois.append(now - newest_now_cap * DT)

            while scan_proc < len(sent_frames) and sent_frames[scan_proc][1] <= t_local_done:
                held_frame = sent_frames[scan_proc]
                scan_proc += 1

            lp = bool(local_pred[t])
            lc = float(local_conf[t])
            if lc >= theta:
                streak = 0
                preds[t] = lp
                latencies[t] = PROC_TIME
                continue

            streak += 1
            if held_frame is not None and (now - held_frame[0] * DT) <= REUSE_MAX:
                cap_t = held_frame[0] - start_idx
                rp = bool(rp_2d[cap_t, 0])
                rc = float(rc_2d[cap_t, 0])
                preds[t] = rp if rc >= lc else lp
                latencies[t] = PROC_TIME
                decision_aois.append(t_local_done - held_frame[0] * DT)
            elif streak >= LOW_CONF_STREAK and (k - last_req_k) >= COOLDOWN_STEPS:
                last_req_k = k
                requests += 1
                req_arr = uplink.send(t_local_done, REQ_BYTES)
                cap_k = _cap_index_at(req_arr, start_idx, end_idx)
                cap_t = cap_k - start_idx
                arr = downlink.send(req_arr, int(fb_2d[cap_t, 0]))
                sent_frames.append((cap_k, arr))

                if arr <= now + TIMEOUT:
                    rp = bool(rp_2d[cap_t, 0])
                    rc = float(rc_2d[cap_t, 0])
                    preds[t] = rp if rc >= lc else lp
                    comp_t = arr + PROC_TIME
                    latencies[t] = comp_t - now
                    decision_aois.append(comp_t - cap_k * DT)
                else:
                    timeouts += 1
                    preds[t] = lp
                    latencies[t] = TIMEOUT
            else:
                preds[t] = lp
                latencies[t] = PROC_TIME

    correct_arr = preds == truth
    total_bytes = int(downlink.bytes + uplink.bytes)
    pos_mask = truth
    fn_count = int(np.sum(pos_mask & (~preds)))
    pos_count = int(np.sum(pos_mask))

    return {
        "preds": preds,
        "correct_arr": correct_arr,
        "accuracy": float(np.mean(correct_arr)),
        "fn_count": fn_count,
        "pos_count": pos_count,
        "miss_rate": float(fn_count / pos_count) if pos_count > 0 else float("nan"),
        "total_bytes": total_bytes,
        "latencies": latencies,
        "latency_mean_ms": 1000.0 * float(np.mean(latencies)),
        "latency_p95_ms": 1000.0 * float(np.percentile(latencies, 95)),
        "decision_aoi_mean_ms": 1000.0 * float(np.mean(decision_aois)) if decision_aois else float("nan"),
        "decision_aoi_p95_ms": 1000.0 * float(np.percentile(decision_aois, 95)) if decision_aois else float("nan"),
        "moment_aoi_mean_ms": 1000.0 * float(np.mean(moment_aois)) if moment_aois else float("nan"),
        "moment_aoi_p95_ms": 1000.0 * float(np.percentile(moment_aois, 95)) if moment_aois else float("nan"),
        "requests": requests,
        "timeouts": timeouts,
    }


# ---------------------------------------------------------------------------
# pilot：僅載入先導段（0–159），決定納入組合、tau/margin、合作攝影機、theta
# ---------------------------------------------------------------------------
def _compute_region_truths(
    frames: list[list[dict[str, Any]]],
    regions: np.ndarray,
) -> np.ndarray:
    """一次走訪所有 frame 計算 `(T, num_regions)` 的地面有／無人標註矩陣。"""
    num_frames = len(frames)
    num_regions = len(regions)
    truths = np.zeros((num_frames, num_regions), dtype=bool)
    step_m = wildtrack.REGION_SIZE_M
    nx = int(round((wildtrack.GRID_WIDTH * wildtrack.GRID_STEP_M) / step_m))
    ny = int(round((wildtrack.GRID_HEIGHT * wildtrack.GRID_STEP_M) / step_m))

    for t, frame in enumerate(frames):
        for person in frame:
            x, y = wildtrack.position_to_xy(person["positionID"])
            ix = int(math.floor((x - wildtrack.ORIGIN_X) / step_m))
            iy = int(math.floor((y - wildtrack.ORIGIN_Y) / step_m))
            if 0 <= ix < nx and 0 <= iy < ny:
                truths[t, ix * ny + iy] = True
    return truths


def run_pilot(
    root: Path = DEFAULT_ROOT,
    cache_path: Path = DEFAULT_PILOT_CACHE,
    geom_cache: Path = DEFAULT_GEOM_CACHE,
    out_dir: Path = DEFAULT_OUT,
) -> Path:
    """只使用先導段快取（0–159）決定所有參數並輸出 `params.json`。"""
    cache = load_detection_cache(cache_path, expected_start=PILOT_START, expected_end=PILOT_END)
    geom = build_or_load_geometry(root=root, geom_cache=geom_cache)
    frames_all = wildtrack.load_annotations(root)
    pilot_frames = frames_all[PILOT_START : PILOT_END + 1]

    regions = geom["regions"]
    truths = _compute_region_truths(pilot_frames, regions)  # (160, 108)
    pos_rates = np.mean(truths, axis=0)
    vis_counts = np.sum(geom["sp_visible"], axis=1)  # (108, 7)

    # 篩選納入的區域與視角：有人比例 20%–80%，且至少兩台看得到（>=20/25 站立點）
    eligible_region_views: dict[int, list[int]] = {}
    combinations: list[tuple[int, int]] = []
    for r_idx in range(len(regions)):
        rate = float(pos_rates[r_idx])
        if rate < MIN_POS_RATE or rate > MAX_POS_RATE:
            continue
        vis_views = [v for v in range(wildtrack.NUM_VIEWS) if int(vis_counts[r_idx, v]) >= MIN_VISIBLE_STANDING]
        if len(vis_views) >= MIN_VISIBLE_VIEWS:
            eligible_region_views[r_idx] = vis_views
            for m_view in vis_views:
                combinations.append((r_idx, m_view))

    if not combinations:
        raise RuntimeError("先導段未找到任何符合納入條件的（區域、移動視角）組合")

    # 1. 掃描 (tau, margin)，挑出所有納入組合單視角平均正確率最高者
    tau_margin_grid: list[dict[str, Any]] = []
    best_tm_acc = -1.0
    best_tau = TAU_GRID[0]
    best_margin = MARGIN_GRID[0]
    best_preds_tbl: np.ndarray | None = None
    best_confs_tbl: np.ndarray | None = None

    for tau in TAU_GRID:
        for margin in MARGIN_GRID:
            preds_tbl, confs_tbl = precompute_judgement_tables(
                cache=cache, geom=geom, cell_views=eligible_region_views, tau=tau, margin=margin
            )
            combo_accs = [
                float(np.mean(preds_tbl[:, r_idx, m_view] == truths[:, r_idx]))
                for r_idx, m_view in combinations
            ]
            mean_acc = float(np.mean(combo_accs))
            tau_margin_grid.append({"tau": tau, "margin": margin, "mean_single_view_acc": mean_acc})
            if mean_acc > best_tm_acc + 1e-12:
                best_tm_acc = mean_acc
                best_tau = tau
                best_margin = margin
                best_preds_tbl = preds_tbl
                best_confs_tbl = confs_tbl

    assert best_preds_tbl is not None and best_confs_tbl is not None

    # 2. 決定每個組合的合作固定攝影機（先導段單視角正確率最高的固定攝影機）
    combo_records: list[dict[str, Any]] = []
    for r_idx, m_view in combinations:
        vis_views = eligible_region_views[r_idx]
        fixed_candidates = [v for v in vis_views if v != m_view]
        m_acc = float(np.mean(best_preds_tbl[:, r_idx, m_view] == truths[:, r_idx]))

        best_f = fixed_candidates[0]
        best_f_acc = -1.0
        for f_view in fixed_candidates:
            f_acc = float(np.mean(best_preds_tbl[:, r_idx, f_view] == truths[:, r_idx]))
            if f_acc > best_f_acc + 1e-12:
                best_f_acc = f_acc
                best_f = f_view

        reg = regions[r_idx]
        combo_records.append(
            {
                "region_idx": int(r_idx),
                "region_bounds": [float(reg[0]), float(reg[1]), float(reg[2]), float(reg[3])],
                "mobile_view": int(m_view),
                "partner_view": int(best_f),
                "visible_views": [int(v) for v in vis_views],
                "pilot_pos_rate": float(pos_rates[r_idx]),
                "pilot_majority_pred": bool(pos_rates[r_idx] >= 0.5),
                "pilot_mobile_acc": m_acc,
                "pilot_partner_acc": best_f_acc,
            }
        )

    # 3. 在 10 Mbps、20 ms、無遺失下掃描 theta，選流量減少 >= 30% 者中 ondemand 正確率最高者（同分取流量低者）
    frame_bytes = cache["frame_bytes"]
    theta_scan: list[dict[str, Any]] = []
    best_qualified: dict[str, Any] | None = None
    fallback_best: dict[str, Any] | None = None

    for theta in THETA_GRID:
        od_accs: list[float] = []
        st_accs: list[float] = []
        od_bytes_list: list[int] = []
        st_bytes_list: list[int] = []

        for rec in combo_records:
            r_idx = rec["region_idx"]
            m_view = rec["mobile_view"]
            f_view = rec["partner_view"]
            lp = best_preds_tbl[:, r_idx, m_view]
            lc = best_confs_tbl[:, r_idx, m_view]
            rp = best_preds_tbl[:, r_idx, f_view]
            rc = best_confs_tbl[:, r_idx, f_view]
            fb = frame_bytes[:, f_view]
            tr = truths[:, r_idx]

            res_st = simulate_single_run(
                "stream", lp, lc, rp, rc, fb, tr,
                bandwidth_mbps=10.0, delay_ms=20.0, loss=0.0,
                theta=theta, start_idx=PILOT_START, seed=0,
            )
            res_od = simulate_single_run(
                "ondemand", lp, lc, rp, rc, fb, tr,
                bandwidth_mbps=10.0, delay_ms=20.0, loss=0.0,
                theta=theta, start_idx=PILOT_START, seed=0,
            )
            st_accs.append(res_st["accuracy"])
            od_accs.append(res_od["accuracy"])
            st_bytes_list.append(res_st["total_bytes"])
            od_bytes_list.append(res_od["total_bytes"])

        st_acc_mean = float(np.mean(st_accs))
        od_acc_mean = float(np.mean(od_accs))
        st_bytes_mean = float(np.mean(st_bytes_list))
        od_bytes_mean = float(np.mean(od_bytes_list))
        red_pct = (
            100.0 * (st_bytes_mean - od_bytes_mean) / st_bytes_mean
            if st_bytes_mean > 0.0
            else 0.0
        )

        entry = {
            "theta": theta,
            "stream_acc": st_acc_mean,
            "ondemand_acc": od_acc_mean,
            "stream_bytes_mean": st_bytes_mean,
            "ondemand_bytes_mean": od_bytes_mean,
            "bytes_reduction_pct": red_pct,
        }
        theta_scan.append(entry)

        if red_pct >= 30.0:
            if best_qualified is None or (
                od_acc_mean > best_qualified["ondemand_acc"] + 1e-12
                or (
                    abs(od_acc_mean - best_qualified["ondemand_acc"]) <= 1e-12
                    and od_bytes_mean < best_qualified["ondemand_bytes_mean"]
                )
            ):
                best_qualified = entry

        if fallback_best is None or red_pct > fallback_best["bytes_reduction_pct"]:
            fallback_best = entry

    chosen_entry = best_qualified if best_qualified is not None else fallback_best
    assert chosen_entry is not None
    chosen_theta = float(chosen_entry["theta"])

    pilot_majority_accs = [
        float(np.mean(np.full(len(truths), rec["pilot_majority_pred"], dtype=bool) == truths[:, rec["region_idx"]]))
        for rec in combo_records
    ]

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    params_path = out_dir / "params.json"
    payload = {
        "pilot_range": [PILOT_START, PILOT_END],
        "formal_range": [FORMAL_START, FORMAL_END],
        "tau": best_tau,
        "margin": best_margin,
        "theta": chosen_theta,
        "theta_qualified_30pct": best_qualified is not None,
        "num_included_regions": len(eligible_region_views),
        "num_combinations": len(combo_records),
        "pilot_accuracy": {
            "single_view_mean": best_tm_acc,
            "local_mobile_mean": float(np.mean([r["pilot_mobile_acc"] for r in combo_records])),
            "partner_view_mean": float(np.mean([r["pilot_partner_acc"] for r in combo_records])),
            "stream_at_theta": chosen_entry["stream_acc"],
            "ondemand_at_theta": chosen_entry["ondemand_acc"],
            "bytes_reduction_pct_at_theta": chosen_entry["bytes_reduction_pct"],
            "pilot_majority_baseline": float(np.mean(pilot_majority_accs)),
        },
        "included_combinations": combo_records,
        "tau_margin_grid": tau_margin_grid,
        "theta_scan": theta_scan,
    }
    with params_path.open("w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    print(
        f"[pilot] 納入 {len(eligible_region_views)} 區、{len(combo_records)} 個組合；"
        f"選定 tau={best_tau}, margin={best_margin}, theta={chosen_theta}；"
        f"輸出：{params_path}"
    )
    return params_path


# ---------------------------------------------------------------------------
# 評估輔助：遮擋分層、移動區塊重抽（Moving Block Bootstrap）與判定
# ---------------------------------------------------------------------------
STRATUM_KEYS = ("occ_low", "occ_mid", "occ_high", "empty")
STRATUM_LABELS = {
    "occ_low": "遮擋 < 0.2",
    "occ_mid": "遮擋 0.2–0.6",
    "occ_high": "遮擋 >= 0.6",
    "empty": "沒人",
}


def compute_occlusion_strata(
    formal_frames: list[list[dict[str, Any]]],
    combinations: list[dict[str, Any]],
    regions: np.ndarray,
    truths: np.ndarray,
) -> np.ndarray:
    """計算正式段每個（時間步、組合）的遮擋分層標籤（僅供評估）。"""
    num_steps = len(formal_frames)
    num_combos = len(combinations)
    strata = np.empty((num_steps, num_combos), dtype=object)

    # 先按 (frame, region) 收集區域內人物 ID，避免重複掃描標註
    region_people: list[dict[int, list[int]]] = []
    step_m = wildtrack.REGION_SIZE_M
    nx = int(round((wildtrack.GRID_WIDTH * wildtrack.GRID_STEP_M) / step_m))
    ny = int(round((wildtrack.GRID_HEIGHT * wildtrack.GRID_STEP_M) / step_m))
    needed_regions = {c["region_idx"] for c in combinations}

    for frame in formal_frames:
        r_map: dict[int, list[int]] = {}
        for person in frame:
            x, y = wildtrack.position_to_xy(person["positionID"])
            ix = int(math.floor((x - wildtrack.ORIGIN_X) / step_m))
            iy = int(math.floor((y - wildtrack.ORIGIN_Y) / step_m))
            if 0 <= ix < nx and 0 <= iy < ny:
                r_idx = ix * ny + iy
                if r_idx in needed_regions:
                    r_map.setdefault(r_idx, []).append(int(person["personID"]))
        region_people.append(r_map)

    # 每個 (t, view) 呼叫一次 view_occlusion_ratios
    needed_views = sorted({int(c["mobile_view"]) for c in combinations})
    for t, frame in enumerate(formal_frames):
        occ_by_view = {v: wildtrack.view_occlusion_ratios(frame, v) for v in needed_views}
        r_map = region_people[t]

        for c_idx, combo in enumerate(combinations):
            r_idx = int(combo["region_idx"])
            m_view = int(combo["mobile_view"])
            if not truths[t, r_idx]:
                strata[t, c_idx] = "empty"
                continue
            pids = r_map.get(r_idx, [])
            if not pids:
                strata[t, c_idx] = "empty"
                continue
            occ_dict = occ_by_view[m_view]
            # 看不到的人視為遮擋 1.0，取區域內所有人之遮擋比例最小值
            min_occ = min(occ_dict.get(pid, 1.0) for pid in pids)
            if min_occ < 0.2:
                strata[t, c_idx] = "occ_low"
            elif min_occ < 0.6:
                strata[t, c_idx] = "occ_mid"
            else:
                strata[t, c_idx] = "occ_high"

    return strata


def moving_block_bootstrap_ci(
    diff_series_pp: np.ndarray,
    block_len: int = MBB_BLOCK_LEN,
    n_boot: int = MBB_SAMPLES,
    seed: int = MBB_SEED,
) -> tuple[float, float, float]:
    """對時間序列做 moving block bootstrap，回傳 `(點估計, 95%下界, 95%上界)`（單位：百分點）。"""
    arr = np.asarray(diff_series_pp, dtype=np.float64)
    L = len(arr)
    if L < block_len:
        raise ValueError(f"序列長度 {L} 小於區塊長度 {block_len}")

    point_est = float(np.mean(arr))
    n_starts = L - block_len + 1
    n_blocks = int(math.ceil(L / block_len))
    rng = np.random.default_rng(seed)

    # 預先切出所有重疊區塊，向量化抽樣 2000 次
    blocks = np.lib.stride_tricks.sliding_window_view(arr, block_len)  # (n_starts, block_len)
    starts = rng.integers(0, n_starts, size=(n_boot, n_blocks))
    sampled = blocks[starts].reshape(n_boot, n_blocks * block_len)[:, :L]
    boot_means = np.mean(sampled, axis=1)
    ci_low, ci_high = np.percentile(boot_means, [2.5, 97.5])
    return point_est, float(ci_low), float(ci_high)


def judge_verdict(bytes_reduction_pct: float, mean_drop_pp: float, ci_high_pp: float) -> str:
    """依實驗設計判定條件回傳「支持」、「僅點估計達標」或「不支持」。"""
    if bytes_reduction_pct >= 30.0 and ci_high_pp <= 3.0:
        return "支持"
    if bytes_reduction_pct >= 30.0 and mean_drop_pp <= 3.0 and ci_high_pp > 3.0:
        return "僅點估計達標"
    return "不支持"


def _safe_nanmean(vals: list[float] | np.ndarray) -> float:
    """對可能全為 NaN 的序列取平均，避免空切片警告。"""
    arr = np.asarray(vals, dtype=np.float64)
    if arr.size == 0 or np.all(np.isnan(arr)):
        return float("nan")
    return float(np.nanmean(arr))


def _fmt_num(val: float, fmt: str = ".3f", suffix: str = "") -> str:
    """格式化數值，NaN 顯示為「–」。"""
    if math.isnan(val):
        return "–"
    return f"{val:{fmt}}{suffix}"


# ---------------------------------------------------------------------------
# run：載入 params.json 與正式段快取（170–399），產出 raw.csv 與 summary.md
# ---------------------------------------------------------------------------
def run_formal(
    root: Path = DEFAULT_ROOT,
    cache_path: Path = DEFAULT_FORMAL_CACHE,
    geom_cache: Path = DEFAULT_GEOM_CACHE,
    out_dir: Path = DEFAULT_OUT,
) -> tuple[Path, Path]:
    """載入先導決定之參數與正式段快取執行完整模擬與統計，輸出 raw.csv 與 summary.md。"""
    out_dir = Path(out_dir)
    params_path = out_dir / "params.json"
    if not params_path.is_file():
        raise FileNotFoundError(f"找不到先導參數檔：{params_path}（請先執行 pilot）")

    with params_path.open("r", encoding="utf-8") as f:
        params = json.load(f)

    tau = float(params["tau"])
    margin = float(params["margin"])
    theta = float(params["theta"])
    combinations: list[dict[str, Any]] = params["included_combinations"]
    num_combos = len(combinations)

    cache = load_detection_cache(cache_path, expected_start=FORMAL_START, expected_end=FORMAL_END)
    geom = build_or_load_geometry(root=root, geom_cache=geom_cache)
    frames_all = wildtrack.load_annotations(root)
    formal_frames = frames_all[FORMAL_START : FORMAL_END + 1]
    num_steps = len(formal_frames)  # 230

    truths = _compute_region_truths(formal_frames, geom["regions"])
    strata = compute_occlusion_strata(formal_frames, combinations, geom["regions"], truths)

    # 依 params.json 納入之區域與可見視角建立區域 -> 視角對應，預先算好判斷表
    cell_views: dict[int, list[int]] = {}
    for combo in combinations:
        r_idx = int(combo["region_idx"])
        if r_idx not in cell_views:
            cell_views[r_idx] = [int(v) for v in combo["visible_views"]]

    preds_tbl, confs_tbl = precompute_judgement_tables(
        cache=cache, geom=geom, cell_views=cell_views, tau=tau, margin=margin
    )
    frame_bytes = cache["frame_bytes"]

    # 先導段多數答案基準正確率（不偷看正式段參數，只用 params.json 內的 pilot_majority_pred）
    pilot_maj_accs = [
        float(
            np.mean(
                np.full(num_steps, bool(combo["pilot_majority_pred"]), dtype=bool)
                == truths[:, int(combo["region_idx"])]
            )
        )
        for combo in combinations
    ]
    pilot_majority_acc = float(np.mean(pilot_maj_accs))

    # 預先整理每個組合在正式段的輸入切片，加快內層模擬
    combo_inputs: list[dict[str, Any]] = []
    for combo in combinations:
        r_idx = int(combo["region_idx"])
        m_view = int(combo["mobile_view"])
        f_view = int(combo["partner_view"])
        fixed_all = sorted(v for v in combo["visible_views"] if int(v) != m_view)
        combo_inputs.append(
            {
                "region_idx": r_idx,
                "mobile_view": m_view,
                "partner_view": f_view,
                "fixed_all": fixed_all,
                "lp": preds_tbl[:, r_idx, m_view],
                "lc": confs_tbl[:, r_idx, m_view],
                "rp_partner": preds_tbl[:, r_idx, f_view],
                "rc_partner": confs_tbl[:, r_idx, f_view],
                "fb_partner": frame_bytes[:, f_view],
                "rp_all": preds_tbl[:, r_idx, fixed_all],
                "rc_all": confs_tbl[:, r_idx, fixed_all],
                "fb_all": frame_bytes[:, fixed_all],
                "truth": truths[:, r_idx],
            }
        )

    raw_rows: list[dict[str, Any]] = []
    summary_groups: dict[tuple[float, float, float, str], list[dict[str, Any]]] = {}
    verdict_rows: list[dict[str, Any]] = []
    # 在 10 Mbps / 20 ms / 0% 記錄每個做法在各遮擋分層的正確與總數
    strat_correct: dict[tuple[str, str], int] = {
        (strat, sk): 0 for strat in STRATEGIES for sk in STRATUM_KEYS
    }
    strat_total: dict[tuple[str, str], int] = {
        (strat, sk): 0 for strat in STRATEGIES for sk in STRATUM_KEYS
    }

    for bw, delay, loss in itertools.product(BWS_MBPS, DELAYS_MS, LOSSES):
        # 為 MBB 收集 stream 與 ondemand 在每個時間步、組合、種子的正確布林矩陣
        step_correct_stream = np.zeros((len(SEEDS), num_combos, num_steps), dtype=np.float64)
        step_correct_ondemand = np.zeros((len(SEEDS), num_combos, num_steps), dtype=np.float64)
        bytes_stream_list: list[int] = []
        bytes_ondemand_list: list[int] = []

        is_ref_net = (bw == 10.0 and delay == 20.0 and loss == 0.0)

        for strat in STRATEGIES:
            for c_idx, ci in enumerate(combo_inputs):
                seed_results: list[dict[str, Any]] = []
                rp = ci["rp_all"] if strat == "stream_all" else ci["rp_partner"]
                rc = ci["rc_all"] if strat == "stream_all" else ci["rc_partner"]
                fb = ci["fb_all"] if strat == "stream_all" else ci["fb_partner"]

                # 無遺失或 local 不受遺失亂數影響時，各 seed 結果完全相同，只跑 1 次再重用
                if loss == 0.0 or strat == "local":
                    base_res = simulate_single_run(
                        strategy=strat,
                        local_pred=ci["lp"],
                        local_conf=ci["lc"],
                        remote_pred=rp,
                        remote_conf=rc,
                        frame_bytes=fb,
                        truth=ci["truth"],
                        bandwidth_mbps=bw,
                        delay_ms=delay,
                        loss=loss,
                        theta=theta,
                        start_idx=FORMAL_START,
                        seed=SEEDS[0],
                    )
                    seed_results = [base_res] * len(SEEDS)
                else:
                    for s in SEEDS:
                        res = simulate_single_run(
                            strategy=strat,
                            local_pred=ci["lp"],
                            local_conf=ci["lc"],
                            remote_pred=rp,
                            remote_conf=rc,
                            frame_bytes=fb,
                            truth=ci["truth"],
                            bandwidth_mbps=bw,
                            delay_ms=delay,
                            loss=loss,
                            theta=theta,
                            start_idx=FORMAL_START,
                            seed=s,
                        )
                        seed_results.append(res)

                for s_idx, res in enumerate(seed_results):
                    if strat == "stream":
                        step_correct_stream[s_idx, c_idx] = res["correct_arr"]
                        bytes_stream_list.append(res["total_bytes"])
                    elif strat == "ondemand":
                        step_correct_ondemand[s_idx, c_idx] = res["correct_arr"]
                        bytes_ondemand_list.append(res["total_bytes"])

                    if is_ref_net:
                        corr_arr = res["correct_arr"]
                        for sk in STRATUM_KEYS:
                            mask = strata[:, c_idx] == sk
                            if np.any(mask):
                                strat_total[(strat, sk)] += int(np.sum(mask))
                                strat_correct[(strat, sk)] += int(np.sum(corr_arr[mask]))

                row = {
                    "bandwidth_mbps": bw,
                    "delay_ms": delay,
                    "loss": loss,
                    "strategy": strat,
                    "region_idx": ci["region_idx"],
                    "mobile_view": ci["mobile_view"],
                    "partner_view": ci["partner_view"],
                    "accuracy": _safe_nanmean([r["accuracy"] for r in seed_results]),
                    "miss_rate": _safe_nanmean([r["miss_rate"] for r in seed_results]),
                    "total_bytes": _safe_nanmean([r["total_bytes"] for r in seed_results]),
                    "MB_sent": _safe_nanmean([r["total_bytes"] / 1e6 for r in seed_results]),
                    "latency_mean_ms": _safe_nanmean([r["latency_mean_ms"] for r in seed_results]),
                    "latency_p95_ms": _safe_nanmean([r["latency_p95_ms"] for r in seed_results]),
                    "decision_aoi_mean_ms": _safe_nanmean([r["decision_aoi_mean_ms"] for r in seed_results]),
                    "decision_aoi_p95_ms": _safe_nanmean([r["decision_aoi_p95_ms"] for r in seed_results]),
                    "moment_aoi_mean_ms": _safe_nanmean([r["moment_aoi_mean_ms"] for r in seed_results]),
                    "moment_aoi_p95_ms": _safe_nanmean([r["moment_aoi_p95_ms"] for r in seed_results]),
                    "requests": _safe_nanmean([r["requests"] for r in seed_results]),
                    "timeouts": _safe_nanmean([r["timeouts"] for r in seed_results]),
                }
                raw_rows.append(row)
                summary_groups.setdefault((bw, delay, loss, strat), []).append(row)

        # 計算該網路條件下 stream vs ondemand 的 230 步時間序列與 MBB 信賴區間
        diff_pp = 100.0 * np.mean(step_correct_stream - step_correct_ondemand, axis=(0, 1))
        mean_drop_pp, ci_low_pp, ci_high_pp = moving_block_bootstrap_ci(diff_pp)
        st_bytes_mean = float(np.mean(bytes_stream_list))
        od_bytes_mean = float(np.mean(bytes_ondemand_list))
        red_pct = 100.0 * (st_bytes_mean - od_bytes_mean) / st_bytes_mean if st_bytes_mean > 0.0 else 0.0
        verdict = judge_verdict(red_pct, mean_drop_pp, ci_high_pp)
        verdict_rows.append(
            {
                "bandwidth_mbps": bw,
                "delay_ms": delay,
                "loss": loss,
                "stream_acc": float(np.mean(step_correct_stream)),
                "ondemand_acc": float(np.mean(step_correct_ondemand)),
                "bytes_reduction_pct": red_pct,
                "mean_drop_pp": mean_drop_pp,
                "ci_low_pp": ci_low_pp,
                "ci_high_pp": ci_high_pp,
                "verdict": verdict,
            }
        )

    out_dir.mkdir(parents=True, exist_ok=True)
    raw_path = out_dir / "raw.csv"
    with raw_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(raw_rows[0].keys()))
        w.writeheader()
        w.writerows(raw_rows)

    # 產生 summary.md
    lines: list[str] = [
        "# exp006 正式段結果摘要",
        "",
        f"- 正式段時間點：{FORMAL_START}–{FORMAL_END}（共 {num_steps} 步，{num_steps * DT:.1f} 秒）",
        f"- 納入組合數：{num_combos} 個（區域數 {params['num_included_regions']}）",
        f"- 先導段固定參數：`tau={tau}`、`margin={margin}`、`theta={theta}`",
        f"- **基準線（永遠猜先導段多數答案）正式段平均正確率**：`{pilot_majority_acc:.3f}`",
        "",
        "## 各網路條件與做法平均結果（對組合與種子取平均）",
        "",
        "| 頻寬 Mbps | 延遲 ms | 遺失 | 做法 | 正確率 | 漏判率 | 總傳輸 MB | 平均延遲 ms | P95 延遲 ms | 決策 AoI 平均 ms | 決策 AoI P95 ms | 時刻 AoI 平均 ms | 時刻 AoI P95 ms |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]

    strat_order = {s: idx for idx, s in enumerate(STRATEGIES)}
    for (bw, delay, loss, strat), rs in sorted(
        summary_groups.items(),
        key=lambda x: (x[0][0], x[0][1], x[0][2], strat_order[x[0][3]]),
    ):
        acc = _safe_nanmean([r["accuracy"] for r in rs])
        miss = _safe_nanmean([r["miss_rate"] for r in rs])
        mb = _safe_nanmean([r["MB_sent"] for r in rs])
        lat_m = _safe_nanmean([r["latency_mean_ms"] for r in rs])
        lat_p = _safe_nanmean([r["latency_p95_ms"] for r in rs])
        d_aoi_m = _safe_nanmean([r["decision_aoi_mean_ms"] for r in rs])
        d_aoi_p = _safe_nanmean([r["decision_aoi_p95_ms"] for r in rs])
        m_aoi_m = _safe_nanmean([r["moment_aoi_mean_ms"] for r in rs])
        m_aoi_p = _safe_nanmean([r["moment_aoi_p95_ms"] for r in rs])
        lines.append(
            f"| {bw:g} | {delay:g} | {loss * 100:g}% | {strat} | "
            f"{_fmt_num(acc, '.3f')} | {_fmt_num(miss, '.3f')} | {_fmt_num(mb, '.2f')} | "
            f"{_fmt_num(lat_m, '.1f')} | {_fmt_num(lat_p, '.1f')} | "
            f"{_fmt_num(d_aoi_m, '.1f')} | {_fmt_num(d_aoi_p, '.1f')} | "
            f"{_fmt_num(m_aoi_m, '.1f')} | {_fmt_num(m_aoi_p, '.1f')} |"
        )

    lines.extend(
        [
            "",
            "## 假設判定表（`ondemand` vs `stream`，Moving Block Bootstrap 塊長 20、2000 次）",
            "",
            "| 頻寬 Mbps | 延遲 ms | 遺失 | `stream` 正確率 | `ondemand` 正確率 | 流量減少 % | 平均下降 (百分點) | 95% 信賴區間 (百分點) | 判定 |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
    )
    for vr in verdict_rows:
        lines.append(
            f"| {vr['bandwidth_mbps']:g} | {vr['delay_ms']:g} | {vr['loss'] * 100:g}% | "
            f"{vr['stream_acc']:.3f} | {vr['ondemand_acc']:.3f} | "
            f"{vr['bytes_reduction_pct']:.1f}% | {vr['mean_drop_pp']:+.2f} | "
            f"[{vr['ci_low_pp']:+.2f}, {vr['ci_high_pp']:+.2f}] | {vr['verdict']} |"
        )

    lines.extend(
        [
            "",
            "## 10 Mbps / 20 ms / 0% 遺失下依遮擋分層之正確率",
            "",
            "| 做法 | 遮擋 < 0.2 | 遮擋 0.2–0.6 | 遮擋 >= 0.6 | 沒人 |",
            "|---|---|---|---|---|",
        ]
    )
    for strat in STRATEGIES:
        cells_str: list[str] = []
        for sk in STRATUM_KEYS:
            tot = strat_total[(strat, sk)]
            cor = strat_correct[(strat, sk)]
            if tot > 0:
                cells_str.append(f"{cor / tot:.3f} (n={tot // len(SEEDS)})")
            else:
                cells_str.append("– (n=0)")
        lines.append(f"| {strat} | " + " | ".join(cells_str) + " |")

    summary_path = out_dir / "summary.md"
    summary_text = "\n".join(lines) + "\n"
    with summary_path.open("w", encoding="utf-8") as f:
        f.write(summary_text)

    print(f"[run] 已輸出：{raw_path} 與 {summary_path}")
    return raw_path, summary_path


# ---------------------------------------------------------------------------
# 命令列介面
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    """建立 `detect`、`geometry`、`pilot`、`run` 子指令解析器。"""
    ap = argparse.ArgumentParser(description="exp006：WILDTRACK 真實畫面與模擬網路實驗")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_det = sub.add_parser("detect", help="縮圖、JPEG 編解碼並執行 YOLOX-m 偵測快取")
    p_det.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    p_det.add_argument("--model", type=Path, default=DEFAULT_MODEL)
    p_det.add_argument("--start", type=int, default=PILOT_START)
    p_det.add_argument("--end", type=int, default=PILOT_END)
    p_det.add_argument("--cache", type=Path, default=None)

    p_geom = sub.add_parser("geometry", help="解析 rectangles.pom 並快取單應矩陣與站立點框")
    p_geom.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    p_geom.add_argument("--geom-cache", type=Path, default=DEFAULT_GEOM_CACHE)
    p_geom.add_argument("--force", action="store_true")

    p_pil = sub.add_parser("pilot", help="僅用先導段快取決定參數並輸出 params.json")
    p_pil.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    p_pil.add_argument("--cache", type=Path, default=DEFAULT_PILOT_CACHE)
    p_pil.add_argument("--geom-cache", type=Path, default=DEFAULT_GEOM_CACHE)
    p_pil.add_argument("--out", type=Path, default=DEFAULT_OUT)

    p_run = sub.add_parser("run", help="以 params.json 與正式段快取執行完整模擬與評估")
    p_run.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    p_run.add_argument("--cache", type=Path, default=DEFAULT_FORMAL_CACHE)
    p_run.add_argument("--geom-cache", type=Path, default=DEFAULT_GEOM_CACHE)
    p_run.add_argument("--out", type=Path, default=DEFAULT_OUT)

    return ap


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    if args.cmd == "detect":
        run_detect(
            root=args.root,
            model_path=args.model,
            start=args.start,
            end=args.end,
            cache_path=args.cache,
        )
    elif args.cmd == "geometry":
        geom = build_or_load_geometry(
            root=args.root,
            geom_cache=args.geom_cache,
            force=args.force,
        )
        print(
            f"[geometry] 擬合點數={geom['fit_counts'].tolist()}，"
            f"平均逆投影誤差(m)={[round(float(e), 3) for e in geom['fit_errors_m']]}"
        )
    elif args.cmd == "pilot":
        run_pilot(
            root=args.root,
            cache_path=args.cache,
            geom_cache=args.geom_cache,
            out_dir=args.out,
        )
    elif args.cmd == "run":
        run_formal(
            root=args.root,
            cache_path=args.cache,
            geom_cache=args.geom_cache,
            out_dir=args.out,
        )


if __name__ == "__main__":
    main()
