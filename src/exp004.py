"""exp004: Homelab tc netem 真實網路量測與 Link 模型比較

功能：
1. 若存在真實量測檔案（預設 results/exp004/netem_raw.csv，或由 --input 指定），
   讀取實測數據並與 src/sim.py 中 Link 模型的預測比較，輸出誤差分析表到 results/exp004/summary.md。
2. 若尚未取得 Homelab 實測檔案，則依既定參數組合執行 src/sim.py 的 Link 模型模擬，
   產出理論預測基準表（實測欄位標註「待 Homelab 實測」），供後續比對使用。

用法：
  python src/exp004.py --quick
  python src/exp004.py
  python src/exp004.py --input results/exp004/netem_raw.csv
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


def predict_link_rtt(
    net: sim.Net,
    count: int,
    interval_ms: float,
    seed: int,
    symmetric_tc: bool = True,
) -> dict:
    """用 src/sim.py 的 Link 模型預測 count 次請求－回傳往返時間。"""
    uplink_net = net if symmetric_tc else sim.Net(1000.0, 0.0, 0.0)
    uplink = sim.Link(uplink_net, np.random.default_rng(seed))
    downlink = sim.Link(net, np.random.default_rng(seed + 1))

    rtts_ms = []
    drops = 0
    interval_s = interval_ms / 1000.0

    for i in range(count):
        t_send = i * interval_s
        req_arr = uplink.send(t_send, sim.REQ_BYTES)
        if req_arr is None:
            drops += 1
            continue
        frame_arr = downlink.send(req_arr, sim.FRAME_BYTES)
        if frame_arr is None:
            drops += 1
            continue
        rtts_ms.append((frame_arr - t_send) * 1000.0)

    arr = np.array(rtts_ms, dtype=float)
    return {
        "pred_mean_ms": float(np.mean(arr)) if arr.size > 0 else float("nan"),
        "pred_p95_ms": float(np.percentile(arr, 95)) if arr.size > 0 else float("nan"),
        "pred_drop_rate": drops / count if count > 0 else 0.0,
    }


def load_netem_csv(path: str) -> dict[tuple, list[dict]]:
    """讀取 vm_client.py 產出的 netem_raw.csv 並依網路設定分組。"""
    groups: dict[tuple, list[dict]] = {}
    with open(path, "r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            g = (
                float(row["bandwidth_mbps"]),
                float(row["delay_ms"]),
                float(row["loss"]),
                float(row["interval_ms"]),
            )
            groups.setdefault(g, []).append(row)
    return groups


def main():
    ap = argparse.ArgumentParser(description="exp004: Homelab netem 實測與 Link 模型比較")
    ap.add_argument("--quick", action="store_true", help="僅執行少量參數預測以快速驗證")
    ap.add_argument("--input", default="results/exp004/netem_raw.csv", help="Homelab 實測 CSV 路徑")
    ap.add_argument("--out", default="results/exp004", help="輸出資料夾路徑")
    ap.add_argument("--seed", type=int, default=42, help="固定亂數種子")
    ap.add_argument(
        "--one-way-tc",
        action="store_true",
        help="若僅在 VM2 套用 tc netem（單向限速與延遲）而非兩端對稱套用，請加此旗標",
    )
    a = ap.parse_args()

    symmetric_tc = not a.one_way_tc
    os.makedirs(a.out, exist_ok=True)
    has_real_data = os.path.exists(a.input)

    rows = []
    if has_real_data:
        groups = load_netem_csv(a.input)
        for idx, (g, samples) in enumerate(sorted(groups.items())):
            bw, delay, loss, interval = g
            pred = predict_link_rtt(
                sim.Net(bw, delay, loss),
                count=len(samples),
                interval_ms=interval,
                seed=a.seed + idx * 10,
                symmetric_tc=symmetric_tc,
            )
            valid = [float(s["measured_rtt_ms"]) for s in samples if int(s["timed_out"]) == 0]
            timeouts = sum(1 for s in samples if int(s["timed_out"]) == 1)
            meas_mean = float(np.mean(valid)) if valid else float("nan")
            meas_p95 = float(np.percentile(valid, 95)) if valid else float("nan")
            err_ms = meas_mean - pred["pred_mean_ms"]
            err_pct = (err_ms / pred["pred_mean_ms"] * 100.0) if pred["pred_mean_ms"] > 0 else float("nan")
            rows.append(
                {
                    "bandwidth_mbps": bw,
                    "delay_ms": delay,
                    "loss": loss,
                    "interval_ms": interval,
                    "samples": len(samples),
                    "meas_mean_ms": meas_mean,
                    "meas_p95_ms": meas_p95,
                    "meas_timeout_rate": timeouts / len(samples),
                    "pred_mean_ms": pred["pred_mean_ms"],
                    "pred_p95_ms": pred["pred_p95_ms"],
                    "pred_drop_rate": pred["pred_drop_rate"],
                    "error_ms": err_ms,
                    "error_pct": err_pct,
                }
            )
    else:
        bws = [2.0, 10.0] if a.quick else [2.0, 5.0, 10.0]
        delays = [20.0] if a.quick else [20.0, 100.0]
        losses = [0.0] if a.quick else [0.0, 0.05]
        intervals = [1000.0] if a.quick else [1000.0, 150.0]
        count = 10 if a.quick else 30

        for idx, (bw, delay, loss, interval) in enumerate(
            itertools.product(bws, delays, losses, intervals)
        ):
            pred = predict_link_rtt(
                sim.Net(bw, delay, loss),
                count=count,
                interval_ms=interval,
                seed=a.seed + idx * 10,
                symmetric_tc=symmetric_tc,
            )
            rows.append(
                {
                    "bandwidth_mbps": bw,
                    "delay_ms": delay,
                    "loss": loss,
                    "interval_ms": interval,
                    "samples": count,
                    "meas_mean_ms": float("nan"),
                    "meas_p95_ms": float("nan"),
                    "meas_timeout_rate": float("nan"),
                    "pred_mean_ms": pred["pred_mean_ms"],
                    "pred_p95_ms": pred["pred_p95_ms"],
                    "pred_drop_rate": pred["pred_drop_rate"],
                    "error_ms": float("nan"),
                    "error_pct": float("nan"),
                }
            )

    raw_path = os.path.join(a.out, "raw.csv")
    with open(raw_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    lines = [
        "| 頻寬 Mbps | 延遲 ms | 遺失 | 請求間隔 ms | 樣本數 | 實測平均 ms | 實測 P95 ms | Link 預測平均 ms | Link 預測 P95 ms | 誤差 ms | 誤差 % |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        if has_real_data:
            meas_m = f"{r['meas_mean_ms']:.1f}"
            meas_p = f"{r['meas_p95_ms']:.1f}"
            err_m = f"{r['error_ms']:+.1f}"
            err_p = f"{r['error_pct']:+.1f}%"
        else:
            meas_m = "待 Homelab 實測"
            meas_p = "待 Homelab 實測"
            err_m = "–"
            err_p = "–"

        lines.append(
            f"| {r['bandwidth_mbps']} | {r['delay_ms']} | {r['loss']} | {r['interval_ms']:.0f} | "
            f"{r['samples']} | {meas_m} | {meas_p} | "
            f"{r['pred_mean_ms']:.1f} | {r['pred_p95_ms']:.1f} | {err_m} | {err_p} |"
        )

    summary_lines = []
    if not has_real_data:
        summary_lines.append(
            f"> 注意：尚未找到 Homelab 實測檔案 `{a.input}`，目前僅輸出 `src/sim.py` 的 `Link` 模型理論預測。"
            "請依 `docs/homelab-run.md` 在 Proxmox VM 上執行量測後，再重新執行本腳本。\n"
        )
    summary_lines.extend(lines)
    summary = "\n".join(summary_lines)

    summary_path = os.path.join(a.out, "summary.md")
    with open(summary_path, "w", encoding="utf-8") as f:
        f.write(summary + "\n")

    print(summary)
    print(f"\n原始資料：{raw_path}")
    print(f"摘要報表：{summary_path}")


if __name__ == "__main__":
    main()
