"""exp002: 過時畫面處置策略（Policy.aoi_max 參數掃描）

沿用 src/sim.py 的離散時間模擬介面，針對 stream 與 ondemand 策略
掃描 aoi_max ∈ {None, 200, 500, 1000} ms（並納入 local 作為基準線），
比較「直接用最新收到的畫面」與「先檢查 AoI 門檻再決定是否採用」
對判斷正確率、延遲、資訊年齡與過時丟棄數的影響。

用法：
  python src/exp002.py                 # 跑完整參數掃描，輸出到 results/exp002/
  python src/exp002.py --quick         # 少量參數，快速確認可以跑
"""
from __future__ import annotations

import argparse
import csv
import itertools
import os

import numpy as np

try:
    from src import sim
except ImportError:
    import sim


AOI_MAX_MS_LIST = [None, 200, 500, 1000]


def format_aoi_label(aoi_max_s: float | None) -> str:
    """將以秒為單位的 aoi_max 轉為可讀的毫秒標籤。"""
    if aoi_max_s is None:
        return "None"
    return str(int(round(aoi_max_s * 1000)))


def safe_nanmean(values: list[float]) -> float:
    """對可能全為 NaN 的序列計算平均值，避免空切片警告。"""
    arr = np.array(values, dtype=float)
    if arr.size == 0 or np.all(np.isnan(arr)):
        return float("nan")
    return float(np.nanmean(arr))


def main():
    ap = argparse.ArgumentParser(description="exp002: 過時畫面 AoI 門檻策略實驗")
    ap.add_argument("--quick", action="store_true", help="僅執行少量參數以快速驗證")
    ap.add_argument("--seeds", type=int, default=5, help="每個設定的隨機種子數")
    ap.add_argument("--out", default="results/exp002", help="輸出資料夾路徑")
    a = ap.parse_args()

    # 重點觀察 2 Mbps 低頻寬擁塞情況，同時保留高頻寬對照
    bws = [2, 10] if a.quick else [2, 5, 10, 20]
    delays = [20] if a.quick else [20, 100]
    losses = [0.0] if a.quick else [0.0, 0.05]
    seeds = range(1 if a.quick else a.seeds)
    sc = sim.Scenario(steps=600 if a.quick else 3000)

    rows = []
    # local 基準線不使用遠端畫面，僅需跑 aoi_max=None
    for bw, d, lo, s in itertools.product(bws, delays, losses, seeds):
        r = sim.run("local", sc, sim.Net(bw, d, lo), sim.Policy(aoi_max=None), seed=s)
        r["aoi_max_ms"] = "None"
        rows.append(r)

    # stream 與 ondemand 掃描四種 AoI 門檻
    for strat, aoi_ms, bw, d, lo, s in itertools.product(
        ["stream", "ondemand"], AOI_MAX_MS_LIST, bws, delays, losses, seeds
    ):
        aoi_s = None if aoi_ms is None else aoi_ms / 1000.0
        r = sim.run(strat, sc, sim.Net(bw, d, lo), sim.Policy(aoi_max=aoi_s), seed=s)
        r["aoi_max_ms"] = format_aoi_label(aoi_s)
        rows.append(r)

    os.makedirs(a.out, exist_ok=True)
    raw_path = os.path.join(a.out, "raw.csv")
    with open(raw_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    keys = [
        "accuracy",
        "MB_sent",
        "latency_mean_ms",
        "latency_p95_ms",
        "aoi_mean_ms",
        "timeouts",
        "stale_drops",
    ]
    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        g = (
            r["bandwidth_mbps"],
            r["delay_ms"],
            r["loss"],
            r["strategy"],
            r["aoi_max_ms"],
        )
        groups.setdefault(g, []).append(r)

    aoi_order = {"None": 0, "200": 1, "500": 2, "1000": 3}
    strat_order = {"local": 0, "ondemand": 1, "stream": 2}

    lines = [
        "| 頻寬 Mbps | 延遲 ms | 遺失 | 策略 | aoi_max (ms) | 正確率 | 傳輸 MB | 平均延遲 ms | P95 延遲 ms | 平均 AoI ms | 超時 | 過時丟棄 |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for g, rs in sorted(
        groups.items(),
        key=lambda x: (x[0][0], x[0][1], x[0][2], strat_order[x[0][3]], aoi_order[x[0][4]]),
    ):
        m = {k: safe_nanmean([r[k] for r in rs]) for k in keys}
        lines.append(
            f"| {g[0]} | {g[1]} | {g[2]} | {g[3]} | {g[4]} | "
            f"{m['accuracy']:.3f} | {m['MB_sent']:.1f} | {m['latency_mean_ms']:.0f} | "
            f"{m['latency_p95_ms']:.0f} | {m['aoi_mean_ms']:.0f} | "
            f"{m['timeouts']:.1f} | {m['stale_drops']:.1f} |"
        )

    summary = "\n".join(lines)
    summary_path = os.path.join(a.out, "summary.md")
    with open(summary_path, "w", encoding="utf-8") as f:
        f.write(summary + "\n")

    print(summary)
    print(f"\n原始資料：{raw_path}")
    print(f"摘要報表：{summary_path}")


if __name__ == "__main__":
    main()
