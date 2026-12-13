"""exp005: tc netem 參數校正與卸載關閉（v1 vs v2）A/B 比較與 Link 模型對照

功能：
1. 讀取舊版腳本（setup_netem.sh，預設 results/exp004/netem_raw.csv）與
   校正版腳本（setup_netem_v2.sh，預設 results/exp005/netem_raw.csv）的實測 CSV。
2. 計算兩組實測的平均值、標準差、P50、P95、離散度（P95 - P50）與超時率，
   並對照 src/sim.py 中 Link 模型的預測結果（沿用 src/exp004.py 的 predict_link_rtt）。
3. 若尚未取得其中一方或雙方實測 CSV，仍會依固定亂數種子產出 Link 預測基準表與待實測標註，
   將完整數值寫入 results/exp005/raw.csv 與 results/exp005/summary.md（UTF-8）。

用法：
  python src/exp005.py --quick
  python src/exp005.py
  python src/exp005.py --v1 results/exp004/netem_raw.csv --v2 results/exp005/netem_raw.csv
"""
from __future__ import annotations

import argparse
import csv
import itertools
import math
import os

import numpy as np

try:
    from src import exp004, sim
except ImportError:
    import exp004
    import sim


def build_default_grid(quick: bool) -> list[tuple[float, float, float, float]]:
    """產生與 run_netem.py / src/exp004.py 一致的網路參數掃描組合。"""
    bws = [2.0, 10.0] if quick else [2.0, 5.0, 10.0]
    delays = [20.0] if quick else [20.0, 100.0]
    losses = [0.0] if quick else [0.0, 0.05]
    intervals = [1000.0] if quick else [1000.0, 150.0]
    return list(itertools.product(bws, delays, losses, intervals))


def summarize_samples(samples: list[dict] | None) -> dict[str, float | int]:
    """統計單一網路參數組合下實測 RTT 的集中趨勢與離散度。"""
    if not samples:
        return {
            "samples": 0,
            "valid": 0,
            "timeout_rate": float("nan"),
            "mean_ms": float("nan"),
            "std_ms": float("nan"),
            "p50_ms": float("nan"),
            "p95_ms": float("nan"),
            "spread_ms": float("nan"),
        }

    valid = [float(s["measured_rtt_ms"]) for s in samples if int(s["timed_out"]) == 0]
    timeouts = sum(1 for s in samples if int(s["timed_out"]) == 1)
    arr = np.array(valid, dtype=float)

    mean_ms = float(np.mean(arr)) if arr.size > 0 else float("nan")
    if arr.size > 1:
        std_ms = float(np.std(arr, ddof=1))
    elif arr.size == 1:
        std_ms = 0.0
    else:
        std_ms = float("nan")
    p50_ms = float(np.percentile(arr, 50)) if arr.size > 0 else float("nan")
    p95_ms = float(np.percentile(arr, 95)) if arr.size > 0 else float("nan")
    spread_ms = (p95_ms - p50_ms) if arr.size > 0 else float("nan")

    return {
        "samples": len(samples),
        "valid": len(valid),
        "timeout_rate": timeouts / len(samples),
        "mean_ms": mean_ms,
        "std_ms": std_ms,
        "p50_ms": p50_ms,
        "p95_ms": p95_ms,
        "spread_ms": spread_ms,
    }


def calc_error(meas_mean: float, pred_mean: float) -> tuple[float, float]:
    """計算實測平均相對 Link 預測平均的絕對誤差 (ms) 與百分比誤差 (%)。"""
    if math.isnan(meas_mean) or math.isnan(pred_mean):
        return float("nan"), float("nan")
    err_ms = meas_mean - pred_mean
    err_pct = (err_ms / pred_mean * 100.0) if pred_mean > 0 else float("nan")
    return err_ms, err_pct


def safe_diff(a: float, b: float) -> float:
    """若兩數皆非 NaN 則回傳 a - b，否則回傳 NaN。"""
    if math.isnan(a) or math.isnan(b):
        return float("nan")
    return a - b


def fmt_mean_std(mean_val: float, std_val: float, fallback: str = "待實測") -> str:
    """將平均與標準差格式化為 Markdown 欄位字串。"""
    if math.isnan(mean_val):
        return fallback
    if math.isnan(std_val):
        return f"{mean_val:.1f}"
    return f"{mean_val:.1f} (±{std_val:.1f})"


def fmt_num(val: float, fmt: str = ".1f", fallback: str = "–") -> str:
    """安全格式化浮點數；若為 NaN 則回傳替代符號。"""
    if math.isnan(val):
        return fallback
    return format(val, fmt)


def build_ab_diagnostics(rows: list[dict]) -> list[str]:
    """當 v1 與 v2 皆有重疊測試點時，產出對齊實驗設計 A 檢核項的摘要觀察。"""
    paired = [r for r in rows if not math.isnan(r["ab_mean_diff_ms"])]
    if not paired:
        return []

    max_abs_mean = max(abs(r["ab_mean_diff_ms"]) for r in paired)
    paired_p95 = [r for r in paired if not math.isnan(r["ab_p95_diff_ms"])]
    max_abs_p95 = max(abs(r["ab_p95_diff_ms"]) for r in paired_p95) if paired_p95 else float("nan")
    std_improved = sum(
        1 for r in paired
        if not math.isnan(r["ab_std_diff_ms"]) and r["ab_std_diff_ms"] <= 0
    )
    spread_improved = sum(
        1 for r in paired
        if not math.isnan(r["ab_spread_diff_ms"]) and r["ab_spread_diff_ms"] <= 0
    )

    notes = [
        "",
        "### A/B 檢核摘要（v2 相對於 v1）",
        f"- 可配對比較之參數組合數：{len(paired)} 組",
        f"- 平均 RTT 最大絕對變化 `max|v2 - v1|`：{max_abs_mean:.1f} ms"
        + (f"；P95 最大絕對變化：{max_abs_p95:.1f} ms" if not math.isnan(max_abs_p95) else ""),
        f"- 標準差降低或持平（`v2_std <= v1_std`）組數：{std_improved}/{len(paired)}；"
        f"離散度降低或持平（`v2_spread <= v1_spread`）組數：{spread_improved}/{len(paired)}",
    ]

    key_pt = next(
        (
            r for r in paired
            if r["bandwidth_mbps"] == 2.0
            and r["delay_ms"] == 20.0
            and r["loss"] == 0.0
            and r["interval_ms"] == 1000.0
        ),
        None,
    )
    if key_pt is not None:
        notes.append(
            "- 指標測試點（2 Mbps, 20 ms, loss=0%, interval=1000 ms）："
            f"v1={key_pt['v1_mean_ms']:.1f} ms（誤差 {key_pt['v1_err_pct']:+.1f}%），"
            f"v2={key_pt['v2_mean_ms']:.1f} ms（誤差 {key_pt['v2_err_pct']:+.1f}%），"
            f"Link 預測={key_pt['pred_mean_ms']:.1f} ms，v2 - v1 = {key_pt['ab_mean_diff_ms']:+.1f} ms"
        )
    return notes


def main() -> None:
    ap = argparse.ArgumentParser(
        description="exp005: 比較舊版(v1)與校正版(v2) tc netem 實測結果及 Link 模型預測"
    )
    ap.add_argument("--quick", action="store_true", help="僅比較少量參數組合以快速驗證")
    ap.add_argument(
        "--v1",
        default="results/exp004/netem_raw.csv",
        help="舊版腳本實測 CSV 路徑（預設 results/exp004/netem_raw.csv）",
    )
    ap.add_argument(
        "--v2",
        default="results/exp005/netem_raw.csv",
        help="新版腳本實測 CSV 路徑（預設 results/exp005/netem_raw.csv）",
    )
    ap.add_argument("--out", default="results/exp005", help="輸出資料夾路徑")
    ap.add_argument("--seed", type=int, default=42, help="固定亂數種子（預設 42）")
    ap.add_argument(
        "--one-way-tc",
        action="store_true",
        help="若僅在單端套用 tc netem 而非雙向對稱套用，請加此旗標",
    )
    a = ap.parse_args()

    symmetric_tc = not a.one_way_tc
    os.makedirs(a.out, exist_ok=True)

    has_v1 = os.path.exists(a.v1)
    has_v2 = os.path.exists(a.v2)
    v1_groups = exp004.load_netem_csv(a.v1) if has_v1 else {}
    v2_groups = exp004.load_netem_csv(a.v2) if has_v2 else {}

    if a.quick:
        combos = build_default_grid(quick=True)
    else:
        union_keys = sorted(set(v1_groups) | set(v2_groups))
        combos = union_keys if union_keys else build_default_grid(quick=False)

    default_count = 10 if a.quick else 30
    rows: list[dict] = []

    for idx, g in enumerate(combos):
        bw, delay, loss, interval = g
        s1 = v1_groups.get(g)
        s2 = v2_groups.get(g)
        pred_count = len(s2) if s2 else (len(s1) if s1 else default_count)

        pred = exp004.predict_link_rtt(
            sim.Net(bw, delay, loss),
            count=pred_count,
            interval_ms=interval,
            seed=a.seed + idx * 10,
            symmetric_tc=symmetric_tc,
        )
        st1 = summarize_samples(s1)
        st2 = summarize_samples(s2)

        v1_err_ms, v1_err_pct = calc_error(float(st1["mean_ms"]), pred["pred_mean_ms"])
        v2_err_ms, v2_err_pct = calc_error(float(st2["mean_ms"]), pred["pred_mean_ms"])

        rows.append(
            {
                "bandwidth_mbps": bw,
                "delay_ms": delay,
                "loss": loss,
                "interval_ms": interval,
                "pred_samples": pred_count,
                "pred_mean_ms": pred["pred_mean_ms"],
                "pred_p95_ms": pred["pred_p95_ms"],
                "pred_drop_rate": pred["pred_drop_rate"],
                "v1_samples": st1["samples"],
                "v1_mean_ms": st1["mean_ms"],
                "v1_std_ms": st1["std_ms"],
                "v1_p50_ms": st1["p50_ms"],
                "v1_p95_ms": st1["p95_ms"],
                "v1_spread_ms": st1["spread_ms"],
                "v1_timeout_rate": st1["timeout_rate"],
                "v1_err_ms": v1_err_ms,
                "v1_err_pct": v1_err_pct,
                "v2_samples": st2["samples"],
                "v2_mean_ms": st2["mean_ms"],
                "v2_std_ms": st2["std_ms"],
                "v2_p50_ms": st2["p50_ms"],
                "v2_p95_ms": st2["p95_ms"],
                "v2_spread_ms": st2["spread_ms"],
                "v2_timeout_rate": st2["timeout_rate"],
                "v2_err_ms": v2_err_ms,
                "v2_err_pct": v2_err_pct,
                "ab_mean_diff_ms": safe_diff(float(st2["mean_ms"]), float(st1["mean_ms"])),
                "ab_p95_diff_ms": safe_diff(float(st2["p95_ms"]), float(st1["p95_ms"])),
                "ab_std_diff_ms": safe_diff(float(st2["std_ms"]), float(st1["std_ms"])),
                "ab_spread_diff_ms": safe_diff(float(st2["spread_ms"]), float(st1["spread_ms"])),
            }
        )

    raw_path = os.path.join(a.out, "raw.csv")
    with open(raw_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    notices = []
    if not has_v1:
        notices.append(
            f"> 注意：尚未找到舊版實測檔案 `{a.v1}`，可執行 `python scripts/docker/run_netem.py` 產生。"
        )
    if not has_v2:
        notices.append(
            f"> 注意：尚未找到新版實測檔案 `{a.v2}`，可執行 `python scripts/docker/run_netem.py --script v2 --out {a.v2}` 產生。"
        )

    table_lines = [
        "| 頻寬 Mbps | 延遲 ms | 遺失 | 間隔 ms | v1 平均(±std) ms | v1 P95-P50 ms | v2 平均(±std) ms | v2 P95-P50 ms | Link 預測 ms | v1 誤差 % | v2 誤差 % | v2 - v1 ms |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        v1_ms_str = fmt_mean_std(r["v1_mean_ms"], r["v1_std_ms"])
        v1_sp_str = fmt_num(r["v1_spread_ms"], ".1f")
        v2_ms_str = fmt_mean_std(r["v2_mean_ms"], r["v2_std_ms"])
        v2_sp_str = fmt_num(r["v2_spread_ms"], ".1f")
        v1_err_str = fmt_num(r["v1_err_pct"], "+.1f") + ("%" if not math.isnan(r["v1_err_pct"]) else "")
        v2_err_str = fmt_num(r["v2_err_pct"], "+.1f") + ("%" if not math.isnan(r["v2_err_pct"]) else "")
        ab_diff_str = fmt_num(r["ab_mean_diff_ms"], "+.1f")

        table_lines.append(
            f"| {r['bandwidth_mbps']} | {r['delay_ms']} | {r['loss']} | {r['interval_ms']:.0f} | "
            f"{v1_ms_str} | {v1_sp_str} | {v2_ms_str} | {v2_sp_str} | "
            f"{r['pred_mean_ms']:.1f} | {v1_err_str} | {v2_err_str} | {ab_diff_str} |"
        )

    summary_parts = []
    if notices:
        summary_parts.extend(notices)
        summary_parts.append("")
    summary_parts.extend(table_lines)
    summary_parts.extend(build_ab_diagnostics(rows))

    summary = "\n".join(summary_parts)
    summary_path = os.path.join(a.out, "summary.md")
    with open(summary_path, "w", encoding="utf-8") as f:
        f.write(summary + "\n")

    print(summary)
    print(f"\n原始資料：{raw_path}")
    print(f"摘要報表：{summary_path}")


if __name__ == "__main__":
    main()
