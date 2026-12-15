"""WILDTRACK 多視角行人資料集讀取、地面區域標籤與視角遮擋近似工具。

本模組僅使用 Python 標準函式庫與 NumPy，提供：
1. 依時間順序讀取並驗證 `annotations_positions/*.json`（400 檔、每人 7 視角）。
2. `positionID` 轉地面座標 `(X, Y)`。
3. 依地面矩形區域 `[x_min, x_max) × [y_min, y_max)` 產生各時間點有／無障礙物標籤。
4. 取得指定時間點與攝影機視角的可見邊界框。
5. 以框底 `ymax` 近似前後距離，估計單一人物框被較近他人覆蓋的聯集面積比例。
6. CLI 摘要輸出（僅印出統計結果，不寫入任何檔案）。
"""
from __future__ import annotations

import argparse
from bisect import bisect_left
import json
from pathlib import Path
from typing import Any

import numpy as np

DEFAULT_ROOT = Path("data/raw/wildtrack/extracted/Wildtrack_dataset")
NUM_FRAMES = 400
NUM_VIEWS = 7
GRID_WIDTH = 480
GRID_HEIGHT = 1440
GRID_STEP_M = 0.025
ORIGIN_X = -3.0
ORIGIN_Y = -9.0
ANNOTATION_DT_SEC = 0.5
REGION_SIZE_M = 2.0


def _is_int(value: Any) -> bool:
    """檢查數值是否為整數（排除布林值）。"""
    return not isinstance(value, bool) and isinstance(value, (int, np.integer))


def _is_number(value: Any) -> bool:
    """檢查數值是否為實數（排除布林值）。"""
    return not isinstance(value, bool) and isinstance(value, (int, float, np.integer, np.floating))


def _parse_frame_index(path: Path) -> int:
    """解析標註檔名的整數時間編號，若格式不符則丟出 ValueError。"""
    if not path.stem.isdigit():
        raise ValueError(f"標註檔名必須為純數字時間編號，收到：{path.name}")
    return int(path.stem)


def position_to_xy(position_id: int) -> tuple[float, float]:
    """將 WILDTRACK 的 `positionID` 轉換為地面座標 `(X, Y)`（單位：公尺）。

    官方公式（480 × 1440 格點，間距 2.5 cm，原點 (-3.0, -9.0)）：
        X = -3.0 + 0.025 * (ID % 480)
        Y = -9.0 + 0.025 * (ID // 480)
    """
    if not _is_int(position_id):
        raise ValueError(f"position_id 必須為整數，收到：{type(position_id).__name__}")
    pid = int(position_id)
    max_id = GRID_WIDTH * GRID_HEIGHT
    if pid < 0 or pid >= max_id:
        raise ValueError(f"position_id 超出合法範圍 [0, {max_id})：{pid}")
    x = ORIGIN_X + GRID_STEP_M * (pid % GRID_WIDTH)
    y = ORIGIN_Y + GRID_STEP_M * (pid // GRID_WIDTH)
    return (x, y)


def load_annotations(root: str | Path = DEFAULT_ROOT) -> list[list[dict[str, Any]]]:
    """依時間順序讀取並驗證 WILDTRACK 標註資料。

    驗證規則：
    - `annotations_positions/` 目錄下必須剛好有 400 個 `.json` 檔案。
    - 每個檔案必須為 list，每個元素皆須含 `personID`、`positionID`、`views`。
    - 每位人物必須剛好有 7 個視角（`viewNum` 涵蓋 0..6 且無重複），
      且每個視角皆須有 `xmin`、`ymin`、`xmax`、`ymax` 數值欄位。
    任何格式或數量異常皆會丟出 `ValueError`。
    """
    ann_dir = Path(root) / "annotations_positions"
    if not ann_dir.is_dir():
        raise ValueError(f"找不到標註目錄：{ann_dir}")

    json_files = sorted(ann_dir.glob("*.json"), key=_parse_frame_index)
    if len(json_files) != NUM_FRAMES:
        raise ValueError(
            f"標註檔數量異常：預期 {NUM_FRAMES} 個，實際找到 {len(json_files)} 個（目錄：{ann_dir}）"
        )

    expected_views = set(range(NUM_VIEWS))
    frames: list[list[dict[str, Any]]] = []

    for file_path in json_files:
        try:
            with file_path.open("r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"讀取或解析標註檔失敗：{file_path.name}") from exc

        if not isinstance(data, list):
            raise ValueError(f"{file_path.name} 頂層格式必須為 list")

        for idx, person in enumerate(data):
            if not isinstance(person, dict):
                raise ValueError(f"{file_path.name} 第 {idx} 筆資料必須為 dict")
            for key in ("personID", "positionID", "views"):
                if key not in person:
                    raise ValueError(f"{file_path.name} 第 {idx} 筆資料缺少欄位 {key}")

            if not _is_int(person["personID"]):
                raise ValueError(f"{file_path.name} 第 {idx} 筆 personID 必須為整數")
            # 驗證 positionID 是否為合法格點編號
            position_to_xy(person["positionID"])

            views = person["views"]
            if not isinstance(views, list) or len(views) != NUM_VIEWS:
                raise ValueError(
                    f"{file_path.name} 人物 {person['personID']} 的 views 數量必須為 {NUM_VIEWS}"
                )

            seen_views: set[int] = set()
            for view in views:
                if not isinstance(view, dict):
                    raise ValueError(
                        f"{file_path.name} 人物 {person['personID']} 的視角項目必須為 dict"
                    )
                for coord_key in ("viewNum", "xmin", "ymin", "xmax", "ymax"):
                    if coord_key not in view or not _is_number(view[coord_key]):
                        raise ValueError(
                            f"{file_path.name} 人物 {person['personID']} 視角缺少或包含非數值欄位 {coord_key}"
                        )
                if not _is_int(view["viewNum"]):
                    raise ValueError(
                        f"{file_path.name} 人物 {person['personID']} 的 viewNum 必須為整數"
                    )
                v_num = int(view["viewNum"])
                if v_num < 0 or v_num >= NUM_VIEWS or v_num in seen_views:
                    raise ValueError(
                        f"{file_path.name} 人物 {person['personID']} 的 viewNum 異常：{v_num}"
                    )
                seen_views.add(v_num)

            if seen_views != expected_views:
                raise ValueError(
                    f"{file_path.name} 人物 {person['personID']} 未包含完整 0..{NUM_VIEWS - 1} 視角"
                )

        frames.append(data)

    return frames


def region_labels(
    frames: list[list[dict[str, Any]]],
    x_min: float,
    x_max: float,
    y_min: float,
    y_max: float,
) -> np.ndarray:
    """回傳每個時間點指定地面矩形區域內是否至少有一人（有／無障礙物）。

    區間定義採含下界、不含上界：`[x_min, x_max) × [y_min, y_max)`。
    """
    if x_min > x_max or y_min > y_max:
        raise ValueError(
            f"無效的區域邊界：x=[{x_min}, {x_max}), y=[{y_min}, {y_max})"
        )

    labels = np.zeros(len(frames), dtype=bool)
    for t, frame in enumerate(frames):
        for person in frame:
            x, y = position_to_xy(person["positionID"])
            if x_min <= x < x_max and y_min <= y < y_max:
                labels[t] = True
                break
    return labels


def _is_invisible_box(view: dict[str, Any]) -> bool:
    """四個座標皆為 -1 時，代表該人物不在該攝影機畫面內。"""
    return (
        view["xmin"] == -1
        and view["ymin"] == -1
        and view["xmax"] == -1
        and view["ymax"] == -1
    )


def view_boxes(
    frame: list[dict[str, Any]],
    view_num: int,
) -> list[dict[str, Any]]:
    """取得單一時間點在指定攝影機視角（`view_num` 0..6）的可見框清單。

    四個座標皆為 `-1` 視為不可見並略過（注意：個別座標如 `ymin` 可能因人物
    頭頂超出畫面邊緣而為負數，不可只因單一座標小於 0 就排除）。

    重要提醒：
    「框存在」只代表該人物的 3D 位置投影在攝影機畫面內，
    **不代表**該人物沒有被其他前景人物或場景物體擋住。
    """
    if not _is_int(view_num):
        raise ValueError(f"view_num 必須為整數，收到：{type(view_num).__name__}")
    v = int(view_num)
    if v < 0 or v >= NUM_VIEWS:
        raise ValueError(f"view_num 必須在 0 到 {NUM_VIEWS - 1} 之間，收到：{v}")

    boxes: list[dict[str, Any]] = []
    for person in frame:
        target_view = None
        for view in person["views"]:
            if int(view["viewNum"]) == v:
                target_view = view
                break
        if target_view is None:
            raise ValueError(f"人物 {person.get('personID')} 缺少視角 {v}")
        if _is_invisible_box(target_view):
            continue
        boxes.append(
            {
                "personID": int(person["personID"]),
                "viewNum": v,
                "xmin": target_view["xmin"],
                "ymin": target_view["ymin"],
                "xmax": target_view["xmax"],
                "ymax": target_view["ymax"],
            }
        )
    return boxes


def _rect_union_area(rects: list[tuple[float, float, float, float]]) -> float:
    """以座標壓縮精確計算多個矩形 `(xmin, ymin, xmax, ymax)` 的聯集面積。"""
    valid = [(x1, y1, x2, y2) for x1, y1, x2, y2 in rects if x2 > x1 and y2 > y1]
    if not valid:
        return 0.0

    xs = sorted({x for x1, _, x2, _ in valid for x in (x1, x2)})
    ys = sorted({y for _, y1, _, y2 in valid for y in (y1, y2)})
    if len(xs) < 2 or len(ys) < 2:
        return 0.0

    covered = np.zeros((len(ys) - 1, len(xs) - 1), dtype=bool)
    for x1, y1, x2, y2 in valid:
        ix1 = bisect_left(xs, x1)
        ix2 = bisect_left(xs, x2)
        iy1 = bisect_left(ys, y1)
        iy2 = bisect_left(ys, y2)
        covered[iy1:iy2, ix1:ix2] = True

    widths = np.diff(np.asarray(xs, dtype=float))
    heights = np.diff(np.asarray(ys, dtype=float))
    cell_areas = np.outer(heights, widths)
    return float(cell_areas[covered].sum())


def estimate_box_occlusion(
    target_box: dict[str, Any],
    all_boxes: list[dict[str, Any]],
) -> float:
    """估計單一人物框被「離該攝影機更近的其他人」覆蓋的聯集面積比例（0.0 ~ 1.0）。

    注意：此處為**啟發式近似，不是資料集提供的真實遮擋標註**。
    若不讀取攝影機外參便無法得知人物與攝影機的真實 3D 距離，
    因此以影像座標中框底 `ymax` 嚴格較大者近似視為離攝影機較近。
    """
    tx1 = float(target_box["xmin"])
    ty1 = float(target_box["ymin"])
    tx2 = float(target_box["xmax"])
    ty2 = float(target_box["ymax"])
    target_area = (tx2 - tx1) * (ty2 - ty1)
    if target_area <= 0.0:
        return 0.0

    target_pid = target_box.get("personID")
    clipped_occluders: list[tuple[float, float, float, float]] = []

    for other in all_boxes:
        if other is target_box:
            continue
        if target_pid is not None and other.get("personID") == target_pid:
            continue
        # 近似假設（非資料集標註）：在未讀外參的情況下，以框底 ymax 較大者視為離攝影機較近
        if float(other["ymax"]) <= ty2:
            continue

        ix1 = max(tx1, float(other["xmin"]))
        iy1 = max(ty1, float(other["ymin"]))
        ix2 = min(tx2, float(other["xmax"]))
        iy2 = min(ty2, float(other["ymax"]))
        if ix2 > ix1 and iy2 > iy1:
            clipped_occluders.append((ix1, iy1, ix2, iy2))

    if not clipped_occluders:
        return 0.0
    union_area = _rect_union_area(clipped_occluders)
    return min(1.0, union_area / target_area)


def view_occlusion_ratios(
    frame: list[dict[str, Any]],
    view_num: int,
) -> dict[int, float]:
    """計算某時間點某視角中每位可見人物的近似遮擋比例。

    回傳 `{personID: 近似遮擋比例}`；此數值依框底 `ymax` 近似前後關係，
    並非 WILDTRACK 資料集提供的標註。
    """
    boxes = view_boxes(frame, view_num)
    return {
        int(box["personID"]): estimate_box_occlusion(box, boxes)
        for box in boxes
    }


def _grid_regions(region_size_m: float = REGION_SIZE_M) -> list[tuple[float, float, float, float]]:
    """將完整 WILDTRACK 地面（12 m × 36 m）切分為邊長 `region_size_m` 的矩形區域。"""
    width_m = GRID_WIDTH * GRID_STEP_M
    height_m = GRID_HEIGHT * GRID_STEP_M
    nx = int(round(width_m / region_size_m))
    ny = int(round(height_m / region_size_m))
    regions: list[tuple[float, float, float, float]] = []
    for ix in range(nx):
        x_min = ORIGIN_X + ix * region_size_m
        x_max = x_min + region_size_m
        for iy in range(ny):
            y_min = ORIGIN_Y + iy * region_size_m
            y_max = y_min + region_size_m
            regions.append((x_min, x_max, y_min, y_max))
    return regions


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="讀取 WILDTRACK 標註並印出視角統計與 2m x 2m 地面障礙物比例。"
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=DEFAULT_ROOT,
        help="WILDTRACK 資料集根目錄（預設：data/raw/wildtrack/extracted/Wildtrack_dataset）",
    )
    args = parser.parse_args(argv)

    frames = load_annotations(args.root)
    n_frames = len(frames)
    avg_people = sum(len(frame) for frame in frames) / n_frames

    print(f"時間點數：{n_frames}（相鄰間隔 {ANNOTATION_DT_SEC:.1f} 秒，共 {n_frames * ANNOTATION_DT_SEC:.1f} 秒）")
    print(f"平均人數：{avg_people:.2f} 人／時間點")
    print("各視角可見框數（註：框存在僅代表投影在畫面內，不代表未被他人遮擋）：")

    for v in range(NUM_VIEWS):
        total_boxes = sum(len(view_boxes(frame, v)) for frame in frames)
        print(
            f"  view {v} (C{v + 1})：總計 {total_boxes:5d} 框（平均 {total_boxes / n_frames:.2f} 框／時間點）"
        )

    regions = _grid_regions(REGION_SIZE_M)
    region_stats: list[tuple[float, float, float, float, float]] = []
    print(f"\n地面 2m x 2m 區域有障礙物時間比例（共 {len(regions)} 區，採含下界不含上界）：")
    for x_min, x_max, y_min, y_max in regions:
        ratio = float(region_labels(frames, x_min, x_max, y_min, y_max).mean())
        region_stats.append((x_min, x_max, y_min, y_max, ratio))
        print(f"  X=[{x_min:5.1f}, {x_max:5.1f}), Y=[{y_min:5.1f}, {y_max:5.1f}) : {ratio * 100:6.2f}%")

    top5 = sorted(
        region_stats,
        key=lambda item: (abs(item[4] - 0.5), item[0], item[2]),
    )[:5]
    print("\n有障礙物時間比例最接近 50% 的 5 區：")
    for rank, (x_min, x_max, y_min, y_max, ratio) in enumerate(top5, start=1):
        print(
            f"  {rank}. X=[{x_min:5.1f}, {x_max:5.1f}), Y=[{y_min:5.1f}, {y_max:5.1f}) : "
            f"{ratio * 100:6.2f}%（與 50% 差距 {abs(ratio - 0.5) * 100:5.2f}%）"
        )


if __name__ == "__main__":
    main()
