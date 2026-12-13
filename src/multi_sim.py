"""exp003: 多設備共用鏈路的請求排程比較

將 src/sim.py 的單設備 ondemand 模擬擴充為 M 台移動設備（M = 1, 2, 4, 8）
共用同一條上行／下行瓶頸鏈路與同一組固定攝影機服務佇列。

比較三種排程策略：
  fifo       先到先服務（不主動剔除即將超時的請求）
  urgency    急迫度優先（EDF 最早截止時間優先＋較久未獲補充優先＋過期剔除）
  freshness  新鮮度優先（LCFS 最新請求優先＋過期剔除，壓低交付畫面的 AoI）

用法：
  python src/multi_sim.py                 # 跑完整參數掃描，輸出到 results/exp003/
  python src/multi_sim.py --quick         # 少量參數，快速確認可以跑
"""
from __future__ import annotations

import argparse
import csv
import itertools
import os
from dataclasses import dataclass

import numpy as np

try:
    from src import sim
except ImportError:
    import sim


@dataclass
class PendingReq:
    """排在固定攝影機下行佇列中的待服務請求。"""

    dev: int
    step_t: int
    t_req: float
    req_arr: float
    deadline: float
    streak: int
    staleness: float
    seq: int


def safe_nanmean(values: list[float]) -> float:
    """對可能為空或全 NaN 的數列取平均，避免空切片警告。"""
    arr = np.array(values, dtype=float)
    if arr.size == 0 or np.all(np.isnan(arr)):
        return float("nan")
    return float(np.nanmean(arr))


def run_multi(
    sched_policy: str,
    num_devices: int,
    sc: sim.Scenario,
    net: sim.Net,
    pol: sim.Policy,
    seed: int,
) -> dict:
    """執行 M 台移動設備共用鏈路的離散事件＋決策步模擬。"""
    if sched_policy not in ("fifo", "urgency", "freshness"):
        raise ValueError(f"未知的排程策略: {sched_policy}")

    # 為每台設備建立獨立的世界狀態與固定攝影機預測
    truths = []
    lps = []
    lows = []
    fps = []
    for m in range(num_devices):
        rng_m = np.random.default_rng(seed * 100 + m)
        t_arr, lp_arr, low_arr, fp_arr = sim.make_world(sc, rng_m)
        truths.append(t_arr)
        lps.append(lp_arr)
        lows.append(low_arr)
        fps.append(fp_arr)

    uplink = sim.Link(net, np.random.default_rng(seed * 100 + 90))
    dl_rng = np.random.default_rng(seed * 100 + 91)
    sched_rng = np.random.default_rng(seed * 100 + 92)

    tx_frame = sim.FRAME_BYTES * 8 / (net.bandwidth_mbps * 1e6)
    delay_s = net.delay_ms / 1000.0

    # 預先填入預設本地端結果，當補充畫面準時抵達時再覆寫對應步數
    preds = np.array(lps, dtype=bool)
    lats = np.full((num_devices, sc.steps), sim.LOCAL_PROC, dtype=float)

    held: list[tuple[int, float] | None] = [None] * num_devices
    streak = [0] * num_devices
    last_req = [-10**9] * num_devices
    last_good_t = [0.0] * num_devices

    queue: list[PendingReq] = []
    # (arr_time, dev, cap_idx, step_t, t_req)
    in_flight_arrivals: list[tuple[float, int, int, int, float]] = []

    downlink_busy = 0.0
    downlink_bytes = 0
    seq_counter = 0

    requests = 0
    timeouts = 0
    dropped_doomed = 0
    stale_drops = 0
    waits: list[float] = []
    queue_waits: list[float] = []
    aois: list[float] = []

    def process_downlink_until(limit_t: float) -> None:
        """推進下行鏈路排程，處理所有傳輸開始時間 <= limit_t 的佇列請求。"""
        nonlocal downlink_busy, downlink_bytes, timeouts, dropped_doomed, queue
        while queue:
            earliest_arr = min(r.req_arr for r in queue)
            tx_start = max(downlink_busy, earliest_arr)
            if tx_start > limit_t:
                break

            eligible = [r for r in queue if r.req_arr <= tx_start]
            if sched_policy in ("urgency", "freshness"):
                feasible = []
                dropped_seqs = set()
                for r in eligible:
                    est_arr = tx_start + tx_frame + delay_s
                    if est_arr > r.deadline:
                        dropped_seqs.add(r.seq)
                        timeouts += 1
                        dropped_doomed += 1
                        waits.append(pol.timeout)
                        lats[r.dev, r.step_t] = sim.LOCAL_PROC + pol.timeout
                    else:
                        feasible.append(r)
                if dropped_seqs:
                    queue = [r for r in queue if r.seq not in dropped_seqs]
                if not feasible:
                    continue
                if sched_policy == "urgency":
                    chosen = min(
                        feasible,
                        key=lambda r: (r.deadline, -r.staleness, -r.streak, r.req_arr, r.seq),
                    )
                else:  # freshness: 最新請求優先（LCFS）
                    chosen = min(
                        feasible,
                        key=lambda r: (-r.req_arr, -r.staleness, r.seq),
                    )
            else:  # fifo
                chosen = min(eligible, key=lambda r: (r.req_arr, r.seq))

            queue = [r for r in queue if r.seq != chosen.seq]
            queue_waits.append(tx_start - chosen.req_arr)
            downlink_busy = tx_start + tx_frame
            downlink_bytes += sim.FRAME_BYTES

            if dl_rng.random() < net.loss:
                timeouts += 1
                waits.append(pol.timeout)
                lats[chosen.dev, chosen.step_t] = sim.LOCAL_PROC + pol.timeout
            else:
                arr = downlink_busy + delay_s
                cap_idx = min(int(chosen.req_arr / sim.DT), sc.steps - 1)
                in_flight_arrivals.append((arr, chosen.dev, cap_idx, chosen.step_t, chosen.t_req))

    def deliver_arrivals_until(limit_t: float) -> None:
        """交付所有抵達時間 <= limit_t 的補充畫面並結算決策。"""
        nonlocal timeouts, stale_drops, in_flight_arrivals
        remaining = []
        ready = []
        for item in in_flight_arrivals:
            if item[0] <= limit_t:
                ready.append(item)
            else:
                remaining.append(item)
        in_flight_arrivals = remaining

        # 依實際抵達時間順序處理，確保 held 覆寫符合時序
        for arr, dev, cap_idx, step_t, t_req in sorted(ready, key=lambda x: x[0]):
            if arr > t_req + pol.timeout:
                timeouts += 1
                waits.append(pol.timeout)
                lats[dev, step_t] = sim.LOCAL_PROC + pol.timeout
            else:
                aoi = arr + sim.REMOTE_PROC - cap_idx * sim.DT
                waits.append(arr - t_req)
                if pol.aoi_max is None or aoi <= pol.aoi_max:
                    preds[dev, step_t] = fps[dev][cap_idx]
                    lats[dev, step_t] = (arr - t_req) + sim.REMOTE_PROC
                    aois.append(aoi)
                    held[dev] = (cap_idx, arr)
                    last_good_t[dev] = arr
                else:
                    stale_drops += 1

    for t in range(sc.steps):
        now = t * sim.DT
        process_downlink_until(now)
        deliver_arrivals_until(now)

        # 以隨機順序處理同一步的設備，避免編號小的設備永久搶佔上行鏈路
        for m in sched_rng.permutation(num_devices):
            if not lows[m][t]:
                streak[m] = 0
                last_good_t[m] = now
                continue

            streak[m] += 1
            if held[m] is not None and now - held[m][0] * sim.DT <= pol.reuse_max:
                preds[m, t] = fps[m][held[m][0]]
                aois.append(now - held[m][0] * sim.DT)
                last_good_t[m] = now
            elif streak[m] >= pol.low_conf_k and t - last_req[m] >= pol.cooldown:
                last_req[m] = t
                requests += 1
                req_arr = uplink.send(now, sim.REQ_BYTES)
                if req_arr is None:
                    timeouts += 1
                    waits.append(pol.timeout)
                    lats[m, t] = sim.LOCAL_PROC + pol.timeout
                else:
                    seq_counter += 1
                    queue.append(
                        PendingReq(
                            dev=int(m),
                            step_t=t,
                            t_req=now,
                            req_arr=req_arr,
                            deadline=now + pol.timeout,
                            streak=streak[m],
                            staleness=now - last_good_t[m],
                            seq=seq_counter,
                        )
                    )

    # 模擬時間步結束後，結算所有仍在佇列或傳輸中的請求
    process_downlink_until(float("inf"))
    deliver_arrivals_until(float("inf"))

    truth_mat = np.array(truths, dtype=bool)
    correct = int(np.sum(preds == truth_mat))
    total_steps = num_devices * sc.steps
    total_bytes = downlink_bytes + uplink.bytes
    timeout_rate = timeouts / requests if requests > 0 else 0.0

    return {
        "M": num_devices,
        "policy": sched_policy,
        "bandwidth_mbps": net.bandwidth_mbps,
        "delay_ms": net.delay_ms,
        "loss": net.loss,
        "seed": seed,
        "accuracy": correct / total_steps,
        "wait_mean_ms": 1000.0 * safe_nanmean(waits),
        "queue_wait_ms": 1000.0 * safe_nanmean(queue_waits),
        "timeout_rate": timeout_rate,
        "latency_mean_ms": 1000.0 * float(np.mean(lats)),
        "aoi_mean_ms": 1000.0 * safe_nanmean(aois),
        "MB_sent": total_bytes / 1e6,
        "requests": requests,
        "timeouts": timeouts,
        "dropped_doomed": dropped_doomed,
        "stale_drops": stale_drops,
    }


def main():
    ap = argparse.ArgumentParser(description="exp003: 多設備請求排程模擬")
    ap.add_argument("--quick", action="store_true", help="僅執行少量參數以快速驗證")
    ap.add_argument("--seeds", type=int, default=5, help="每個設定的隨機種子數")
    ap.add_argument("--out", default="results/exp003", help="輸出資料夾路徑")
    a = ap.parse_args()

    m_list = [1, 4] if a.quick else [1, 2, 4, 8]
    policies = ["fifo", "urgency", "freshness"]
    bws = [2, 10] if a.quick else [2, 5, 10]
    delays = [20] if a.quick else [20, 100]
    losses = [0.0] if a.quick else [0.0, 0.05]
    seeds = range(1 if a.quick else a.seeds)
    sc = sim.Scenario(steps=600 if a.quick else 3000)
    pol = sim.Policy()

    rows = []
    for m, p, bw, d, lo, s in itertools.product(m_list, policies, bws, delays, losses, seeds):
        rows.append(run_multi(p, m, sc, sim.Net(bw, d, lo), pol, seed=s))

    os.makedirs(a.out, exist_ok=True)
    raw_path = os.path.join(a.out, "raw.csv")
    with open(raw_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    keys = [
        "accuracy",
        "wait_mean_ms",
        "queue_wait_ms",
        "timeout_rate",
        "aoi_mean_ms",
        "MB_sent",
        "dropped_doomed",
    ]
    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        g = (r["M"], r["bandwidth_mbps"], r["delay_ms"], r["loss"], r["policy"])
        groups.setdefault(g, []).append(r)

    pol_order = {"fifo": 0, "urgency": 1, "freshness": 2}
    lines = [
        "| 設備數 M | 頻寬 Mbps | 延遲 ms | 遺失 | 排程策略 | 正確率 | 平均等待 ms | 佇列等待 ms | 超時率 | 平均 AoI ms | 傳輸 MB | 過期剔除 |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for g, rs in sorted(
        groups.items(),
        key=lambda x: (x[0][0], x[0][1], x[0][2], x[0][3], pol_order[x[0][4]]),
    ):
        m = {k: safe_nanmean([r[k] for r in rs]) for k in keys}
        lines.append(
            f"| {g[0]} | {g[1]} | {g[2]} | {g[3]} | {g[4]} | "
            f"{m['accuracy']:.3f} | {m['wait_mean_ms']:.0f} | {m['queue_wait_ms']:.0f} | "
            f"{m['timeout_rate']:.3f} | {m['aoi_mean_ms']:.0f} | "
            f"{m['MB_sent']:.1f} | {m['dropped_doomed']:.1f} |"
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
