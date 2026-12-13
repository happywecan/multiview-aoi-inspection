"""exp001: 多視角巡檢的資訊交換策略 — 離散時間玩具模擬 (toy model)

比較三種資訊取得方式：
  local    只用移動設備自己的畫面
  stream   固定攝影機持續傳送每一張畫面
  ondemand 本地信心連續偏低時，才向固定攝影機請求一張畫面

網路模型：單一瓶頸鏈路，頻寬 B、單向延遲 d、封包遺失率 p，FIFO 佇列。
這不是真實影像實驗；目的是先把指標、實驗流程和程式介面定下來，
之後再把「畫面辨識」換成真的影片重播，把「網路模型」換成 Linux tc netem。

用法：
  python src/sim.py                 # 跑完整參數掃描，輸出到 results/exp001/
  python src/sim.py --quick         # 少量參數，快速確認可以跑
"""
from __future__ import annotations

import argparse
import csv
import itertools
import os
from dataclasses import dataclass, asdict

import numpy as np

FPS = 10                 # 每秒 10 個決策步
DT = 1.0 / FPS
FRAME_BYTES = 50_000     # 一張壓縮畫面約 50 KB
REQ_BYTES = 200          # 請求封包
LOCAL_PROC = 0.03        # 本地辨識 30 ms
REMOTE_PROC = 0.03       # 收到補充畫面後辨識 30 ms


@dataclass
class Scenario:
    steps: int = 3000            # 300 秒
    p_obstacle_switch: float = 0.02
    p_occlusion_start: float = 0.01
    occlusion_len: int = 40      # 被遮擋 4 秒
    acc_local_clear: float = 0.95
    acc_local_occluded: float = 0.55
    acc_fixed: float = 0.92


@dataclass
class Net:
    bandwidth_mbps: float
    delay_ms: float
    loss: float


@dataclass
class Policy:
    low_conf_k: int = 3          # 連續 k 步信心偏低才請求
    cooldown: int = 5            # 請求冷卻 0.5 秒
    reuse_max: float = 0.5       # 補充畫面在 0.5 秒內可重複沿用
    timeout: float = 0.5         # 等待補充畫面上限 0.5 秒
    aoi_max: float | None = None # 補充畫面超過這個年齡就不採用（None = 不檢查）


def make_world(sc: Scenario, rng):
    truth = np.zeros(sc.steps, dtype=bool)
    occl = np.zeros(sc.steps, dtype=bool)
    state, left = False, 0
    for t in range(sc.steps):
        if rng.random() < sc.p_obstacle_switch:
            state = not state
        truth[t] = state
        if left == 0 and rng.random() < sc.p_occlusion_start:
            left = sc.occlusion_len
        if left > 0:
            occl[t] = True
            left -= 1
    # 本地辨識：遮擋時正確率下降、信心偏低
    acc_l = np.where(occl, sc.acc_local_occluded, sc.acc_local_clear)
    local_ok = rng.random(sc.steps) < acc_l
    local_pred = np.where(local_ok, truth, ~truth)
    # 遮擋時 90% 的步數信心偏低；未遮擋時偶爾（3%）誤判為低信心
    local_low_conf = (occl & (rng.random(sc.steps) < 0.9)) | (~occl & (rng.random(sc.steps) < 0.03))
    fixed_ok = rng.random(sc.steps) < sc.acc_fixed
    fixed_pred = np.where(fixed_ok, truth, ~truth)
    return truth, local_pred, local_low_conf, fixed_pred


class Link:
    """FIFO 瓶頸鏈路：回傳每個封包的抵達時間（遺失回傳 None）。"""

    def __init__(self, net: Net, rng):
        self.net, self.rng = net, rng
        self.busy_until = 0.0
        self.bytes = 0

    def send(self, t_send: float, nbytes: int):
        self.bytes += nbytes
        tx = nbytes * 8 / (self.net.bandwidth_mbps * 1e6)
        start = max(t_send, self.busy_until)
        self.busy_until = start + tx
        if self.rng.random() < self.net.loss:
            return None
        return self.busy_until + self.net.delay_ms / 1000


def run(strategy: str, sc: Scenario, net: Net, pol: Policy, seed: int):
    rng = np.random.default_rng(seed)
    truth, lp, low, fp = make_world(sc, rng)
    link = Link(net, np.random.default_rng(seed + 1))
    uplink = Link(net, np.random.default_rng(seed + 2))  # 請求方向
    correct = fn = fp_cnt = 0
    latencies, aois = [], []
    requests = timeouts = stale_drops = 0

    # stream：預先排好每張畫面的抵達時間
    arrivals = []
    if strategy == "stream":
        for t in range(sc.steps):
            arrivals.append(link.send(t * DT, FRAME_BYTES))
    newest_idx = -1   # stream 模式下已抵達的最新畫面
    scan = 0
    held = None      # ondemand 模式下手上最新的補充畫面 (畫面索引, 抵達時間)
    streak = 0
    last_req = -10**9

    for t in range(sc.steps):
        now = t * DT
        pred, lat = lp[t], LOCAL_PROC
        if strategy == "stream":
            # FIFO 鏈路：抵達時間單調遞增，往前推進指標找出 now 之前抵達的最新畫面
            while scan <= t:
                arr = arrivals[scan]
                if arr is None:          # 遺失，跳過
                    scan += 1
                elif arr <= now:
                    newest_idx = scan
                    scan += 1
                else:
                    break
        if strategy == "stream" and low[t]:
            j = newest_idx
            if j >= 0:
                aoi = now - j * DT
                if pol.aoi_max is None or aoi <= pol.aoi_max:
                    pred, lat = fp[j], LOCAL_PROC + REMOTE_PROC
                    aois.append(aoi)
                else:
                    stale_drops += 1
        elif strategy == "ondemand":
            streak = streak + 1 if low[t] else 0
            if low[t] and held is not None and held[1] <= now and now - held[0] * DT <= pol.reuse_max:
                # 手上的補充畫面還夠新，直接沿用，不再請求
                pred = fp[held[0]]
                aois.append(now - held[0] * DT)
            elif streak >= pol.low_conf_k and t - last_req >= pol.cooldown:
                last_req = t
                requests += 1
                req_arr = uplink.send(now, REQ_BYTES)
                arr = link.send(req_arr, FRAME_BYTES) if req_arr is not None else None
                if arr is None or arr - now > pol.timeout:
                    timeouts += 1
                    lat = LOCAL_PROC + pol.timeout      # 等到超時才用本地結果
                else:
                    cap_idx = min(int(req_arr / DT), sc.steps - 1)  # 攝影機收到請求時的畫面
                    aoi = arr + REMOTE_PROC - cap_idx * DT
                    if pol.aoi_max is None or aoi <= pol.aoi_max:
                        pred = fp[cap_idx]
                        lat = (arr - now) + REMOTE_PROC
                        aois.append(aoi)
                        held = (cap_idx, arr)
                    else:
                        stale_drops += 1
        latencies.append(lat)
        if pred == truth[t]:
            correct += 1
        elif truth[t]:
            fn += 1
        else:
            fp_cnt += 1

    total_bytes = link.bytes + uplink.bytes
    return {
        "strategy": strategy,
        "bandwidth_mbps": net.bandwidth_mbps,
        "delay_ms": net.delay_ms,
        "loss": net.loss,
        "aoi_max": pol.aoi_max,
        "seed": seed,
        "accuracy": correct / sc.steps,
        "false_neg": fn,
        "false_pos": fp_cnt,
        "MB_sent": total_bytes / 1e6,
        "latency_mean_ms": 1000 * float(np.mean(latencies)),
        "latency_p95_ms": 1000 * float(np.percentile(latencies, 95)),
        "aoi_mean_ms": 1000 * float(np.mean(aois)) if aois else float("nan"),
        "requests": requests,
        "timeouts": timeouts,
        "stale_drops": stale_drops,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--seeds", type=int, default=5)
    ap.add_argument("--out", default="results/exp001")
    a = ap.parse_args()

    bws = [5, 20] if a.quick else [2, 5, 10, 20]
    delays = [50] if a.quick else [20, 100]
    losses = [0.0] if a.quick else [0.0, 0.05]
    seeds = range(1 if a.quick else a.seeds)
    sc = Scenario(steps=600 if a.quick else 3000)

    rows = []
    for strat, bw, d, lo, s in itertools.product(["local", "stream", "ondemand"], bws, delays, losses, seeds):
        rows.append(run(strat, sc, Net(bw, d, lo), Policy(), seed=s))

    os.makedirs(a.out, exist_ok=True)
    path = os.path.join(a.out, "raw.csv")
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    # 依 (策略, 頻寬, 延遲, 遺失) 取平均，輸出 markdown 摘要
    keys = ["accuracy", "MB_sent", "latency_mean_ms", "aoi_mean_ms", "timeouts"]
    groups = {}
    for r in rows:
        g = (r["strategy"], r["bandwidth_mbps"], r["delay_ms"], r["loss"])
        groups.setdefault(g, []).append(r)
    lines = ["| 策略 | 頻寬 Mbps | 延遲 ms | 遺失 | 正確率 | 傳輸 MB | 平均延遲 ms | 平均 AoI ms | 超時 |",
             "|---|---|---|---|---|---|---|---|---|"]
    for g, rs in sorted(groups.items(), key=lambda x: (x[0][1], x[0][2], x[0][3], x[0][0])):
        m = {k: (np.nanmean(v) if not np.all(np.isnan(v)) else float('nan'))
             for k in keys for v in [np.array([r[k] for r in rs], dtype=float)]}
        lines.append(f"| {g[0]} | {g[1]} | {g[2]} | {g[3]} | {m['accuracy']:.3f} | {m['MB_sent']:.1f} | "
                     f"{m['latency_mean_ms']:.0f} | {m['aoi_mean_ms']:.0f} | {m['timeouts']:.1f} |")
    summary = "\n".join(lines)
    with open(os.path.join(a.out, "summary.md"), "w") as f:
        f.write(summary + "\n")
    print(summary)
    print(f"\n原始資料：{path}")


if __name__ == "__main__":
    main()
