"""exp007：以真實 TCP 封包重播 exp006 策略之主控與分析模組。

子指令：
1. `plan`：讀取 exp006 正式段快取、幾何、params.json 與判斷表，產生
   `data/raw/exp007/plan_all.json`（94 組）、`plan_docker.json`（種子 7 抽 12 組）
   與 `judgement_tables.npz`。
2. `docker`：使用既有 `docker-client:latest` 映像建立 12 對獨立容器與 internal bridge
   網路，雙向套用 `setup_netem_v2.sh`（於容器內先轉 LF），同步啟動 12 組 client
   依序執行 `stream` 與 `ondemand`，原始結果存至 `data/raw/exp007/docker/`，
   並於 `finally` 清除所有 `exp007_` 開頭的容器與網路。
3. `lan`：直接匯入 `exp007_client` 對遠端 `camera_server.py` 分批（預設 10 條）執行
   `plan_all.json`，結果存至 `data/raw/exp007/lan/`（不將任何 IP 寫入輸出檔）。
4. `analyze`：以與 `exp006.simulate_single_run` 完全相同的規則與時間點重算
   `local`、`stream`、`ondemand`、`stream_wait` 各指標，於 Docker 部分同步跑
   `exp006.simulate_single_run` 直接對照，輸出 `results/exp007/raw.csv` 與 `summary.md`。
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
import json
import math
from pathlib import Path
import shutil
import subprocess
import sys
import time
from typing import Any

import numpy as np

try:
    from src import exp006, exp007_client, wildtrack
except ImportError:
    import exp006  # type: ignore[no-redef]
    import exp007_client  # type: ignore[no-redef]
    import wildtrack  # type: ignore[no-redef]


# ---------------------------------------------------------------------------
# 預設路徑與實驗常數（嚴格對應 experiments/exp007/README.md）
# ---------------------------------------------------------------------------
REPO_ROOT = Path(__file__).resolve().parent.parent
RAW_DIR = Path("data/raw/exp007")
PLAN_ALL_PATH = RAW_DIR / "plan_all.json"
PLAN_DOCKER_PATH = RAW_DIR / "plan_docker.json"
TABLES_NPZ_PATH = RAW_DIR / "judgement_tables.npz"
DOCKER_RAW_DIR = RAW_DIR / "docker"
LAN_RAW_DIR = RAW_DIR / "lan"
RESULTS_DIR = Path("results/exp007")

DOCKER_IMAGE = "docker-client:latest"
DOCKER_SEED = 7
DOCKER_NUM_COMBOS = 12
DOCKER_REPEATS = 2
DOCKER_CONDITIONS: list[tuple[float, float, float]] = [
    (10.0, 20.0, 0.0),
    (2.0, 100.0, 0.01),
    (2.0, 100.0, 0.05),
    (1.0, 100.0, 0.0),
    (0.5, 20.0, 0.0),
]

EVAL_STRATEGIES = ("local", "stream", "ondemand", "stream_wait")


# ---------------------------------------------------------------------------
# plan 子指令
# ---------------------------------------------------------------------------
def run_plan(
    root: Path = exp006.DEFAULT_ROOT,
    formal_cache: Path = exp006.DEFAULT_FORMAL_CACHE,
    geom_cache: Path = exp006.DEFAULT_GEOM_CACHE,
    params_path: Path = exp006.DEFAULT_OUT / "params.json",
    out_dir: Path = RAW_DIR,
) -> tuple[Path, Path, Path]:
    """產生 plan_all.json（94 組）、plan_docker.json（12 組）與 judgement_tables.npz。"""
    params_path = Path(params_path)
    if not params_path.is_file():
        raise FileNotFoundError(f"找不到 exp006 參數檔：{params_path}")

    with params_path.open("r", encoding="utf-8") as f:
        params = json.load(f)

    tau = float(params["tau"])
    margin = float(params["margin"])
    theta = float(params["theta"])
    combinations: list[dict[str, Any]] = params["included_combinations"]
    num_combos = len(combinations)

    cache = exp006.load_detection_cache(
        formal_cache, expected_start=exp006.FORMAL_START, expected_end=exp006.FORMAL_END
    )
    geom = exp006.build_or_load_geometry(root=root, geom_cache=geom_cache)
    frames_all = wildtrack.load_annotations(root)
    formal_frames = frames_all[exp006.FORMAL_START : exp006.FORMAL_END + 1]
    num_steps = len(formal_frames)

    truths = exp006._compute_region_truths(formal_frames, geom["regions"])
    cell_views: dict[int, list[int]] = {}
    for combo in combinations:
        r_idx = int(combo["region_idx"])
        if r_idx not in cell_views:
            cell_views[r_idx] = [int(v) for v in combo["visible_views"]]

    preds_tbl, confs_tbl = exp006.precompute_judgement_tables(
        cache=cache, geom=geom, cell_views=cell_views, tau=tau, margin=margin
    )
    frame_bytes = cache["frame_bytes"]

    combo_ids = np.arange(num_combos, dtype=np.int32)
    region_idx_arr = np.zeros(num_combos, dtype=np.int32)
    mobile_view_arr = np.zeros(num_combos, dtype=np.int32)
    partner_view_arr = np.zeros(num_combos, dtype=np.int32)
    local_pred_arr = np.zeros((num_combos, num_steps), dtype=bool)
    local_conf_arr = np.zeros((num_combos, num_steps), dtype=np.float32)
    remote_pred_arr = np.zeros((num_combos, num_steps), dtype=bool)
    remote_conf_arr = np.zeros((num_combos, num_steps), dtype=np.float32)
    frame_bytes_arr = np.zeros((num_combos, num_steps), dtype=np.int64)
    truth_arr = np.zeros((num_combos, num_steps), dtype=bool)

    plan_combos: list[dict[str, Any]] = []
    for cid, combo in enumerate(combinations):
        r_idx = int(combo["region_idx"])
        m_view = int(combo["mobile_view"])
        f_view = int(combo["partner_view"])

        region_idx_arr[cid] = r_idx
        mobile_view_arr[cid] = m_view
        partner_view_arr[cid] = f_view
        local_pred_arr[cid] = preds_tbl[:, r_idx, m_view]
        local_conf_arr[cid] = confs_tbl[:, r_idx, m_view]
        remote_pred_arr[cid] = preds_tbl[:, r_idx, f_view]
        remote_conf_arr[cid] = confs_tbl[:, r_idx, f_view]
        frame_bytes_arr[cid] = frame_bytes[:, f_view]
        truth_arr[cid] = truths[:, r_idx]

        plan_combos.append(
            {
                "id": cid,
                "region_idx": r_idx,
                "mobile_view": m_view,
                "partner_view": f_view,
                "sizes": [int(x) for x in frame_bytes_arr[cid].tolist()],
                "local_conf": [float(x) for x in local_conf_arr[cid].tolist()],
            }
        )

    rng = np.random.default_rng(DOCKER_SEED)
    picked_n = min(DOCKER_NUM_COMBOS, num_combos)
    docker_ids = sorted(int(x) for x in rng.choice(num_combos, picked_n, replace=False))
    docker_combos = [plan_combos[cid] for cid in docker_ids]

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    plan_all_path = out_dir / "plan_all.json"
    plan_docker_path = out_dir / "plan_docker.json"
    tables_path = out_dir / "judgement_tables.npz"

    base_meta = {
        "dt": exp006.DT,
        "theta": theta,
        "tau": tau,
        "margin": margin,
        "start_idx": exp006.FORMAL_START,
        "end_idx": exp006.FORMAL_END,
    }
    with plan_all_path.open("w", encoding="utf-8") as f:
        json.dump({**base_meta, "combos": plan_combos}, f, ensure_ascii=False)
    with plan_docker_path.open("w", encoding="utf-8") as f:
        json.dump({**base_meta, "combos": docker_combos}, f, ensure_ascii=False)

    np.savez_compressed(
        tables_path,
        combo_ids=combo_ids,
        region_idx=region_idx_arr,
        mobile_view=mobile_view_arr,
        partner_view=partner_view_arr,
        local_pred=local_pred_arr,
        local_conf=local_conf_arr,
        remote_pred=remote_pred_arr,
        remote_conf=remote_conf_arr,
        frame_bytes=frame_bytes_arr,
        truth=truth_arr,
        docker_combo_ids=np.asarray(docker_ids, dtype=np.int32),
        tau=np.float64(tau),
        margin=np.float64(margin),
        theta=np.float64(theta),
        dt=np.float64(exp006.DT),
        start_idx=np.int32(exp006.FORMAL_START),
        end_idx=np.int32(exp006.FORMAL_END),
    )

    print(
        f"[plan] 已輸出 {plan_all_path}（{len(plan_combos)} 組）、"
        f"{plan_docker_path}（{len(docker_combos)} 組，id={docker_ids}）與 {tables_path}"
    )
    return plan_all_path, plan_docker_path, tables_path


# ---------------------------------------------------------------------------
# docker 子指令（環境 A：12 對獨立容器 + internal bridge + setup_netem_v2.sh）
# ---------------------------------------------------------------------------
def _run_cmd(
    cmd: list[str],
    *,
    capture: bool = True,
    check: bool = True,
    text: bool = True,
) -> subprocess.CompletedProcess:
    """執行系統指令。"""
    return subprocess.run(cmd, capture_output=capture, check=check, text=text)


def _cleanup_exp007_docker_resources() -> None:
    """僅清除名稱以 exp007_ 開頭的容器與網路，絕不碰其他容器或網路。"""
    ps = _run_cmd(
        ["docker", "ps", "-a", "--filter", "name=^exp007_", "--format", "{{.Names}}"],
        check=False,
    )
    containers = [
        line.strip()
        for line in (ps.stdout or "").splitlines()
        if line.strip().startswith("exp007_")
    ]
    if containers:
        _run_cmd(["docker", "rm", "-f", *containers], check=False)

    nets = _run_cmd(
        ["docker", "network", "ls", "--filter", "name=^exp007_", "--format", "{{.Name}}"],
        check=False,
    )
    net_names = [
        line.strip()
        for line in (nets.stdout or "").splitlines()
        if line.strip().startswith("exp007_")
    ]
    for net in net_names:
        _run_cmd(["docker", "network", "rm", net], check=False)


def _detect_container_iface(container_name: str) -> str:
    """偵測容器內部的全域 IPv4 網卡名稱（通常為 eth0）。"""
    res = _run_cmd(
        ["docker", "exec", container_name, "ip", "-o", "-4", "addr", "show", "scope", "global"],
        check=True,
    )
    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            return parts[1].split("@", 1)[0]
    return "eth0"


def _wait_container_server(client_name: str, timeout_s: float = 20.0) -> None:
    """等待容器內的 server:5007 開始監聽。"""
    probe = (
        "import socket; "
        "s = socket.create_connection(('server', 5007), timeout=1.0); "
        "s.close()"
    )
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        res = _run_cmd(["docker", "exec", client_name, "python3", "-c", probe], check=False)
        if res.returncode == 0:
            return
        time.sleep(0.25)
    raise TimeoutError(f"等待 {client_name} 連線至 server:5007 逾時（>{timeout_s:.0f}s）")


def _prepare_and_apply_netem(
    container_name: str,
    iface: str,
    bw_mbps: float,
    delay_ms: float,
    loss_frac: float,
) -> None:
    """於容器內將 setup_netem_v2.sh 複製到 /tmp 去除 \\r，再執行 apply。"""
    loss_pct = loss_frac * 100.0
    prep_cmd = (
        "tr -d '\\r' < /app/scripts/netem/setup_netem_v2.sh > /tmp/setup_netem_v2.sh "
        "&& chmod 755 /tmp/setup_netem_v2.sh"
    )
    _run_cmd(["docker", "exec", container_name, "sh", "-c", prep_cmd], check=True)
    _run_cmd(
        [
            "docker",
            "exec",
            container_name,
            "bash",
            "/tmp/setup_netem_v2.sh",
            "apply",
            iface,
            f"{bw_mbps:g}",
            f"{delay_ms:g}",
            f"{loss_pct:g}",
        ],
        check=True,
    )


def _run_docker_mode_for_pair(
    idx: int,
    cid: int,
    client_iface: str,
    mode: str,
    start_delay: float,
) -> dict[str, Any]:
    """在指定 client 容器執行單一模式並透過 docker exec cat 取回輸出 JSON。"""
    client_name = f"exp007_c_{idx}"
    out_in_container = f"/tmp/out_{mode}.json"
    _run_cmd(
        [
            "docker",
            "exec",
            client_name,
            "python3",
            "/app/src/exp007_client.py",
            "--host",
            "server",
            "--port",
            "5007",
            "--plan",
            f"/plans/combo_{cid}.json",
            "--out",
            out_in_container,
            "--batch",
            "1",
            "--modes",
            mode,
            "--iface",
            client_iface,
            "--start-delay",
            str(start_delay),
        ],
        check=True,
    )
    cat_res = _run_cmd(["docker", "exec", client_name, "cat", out_in_container], check=True)
    parsed = json.loads(cat_res.stdout)
    rec = parsed["results"][0]
    iface_stat = parsed.get("iface_stats", {}).get(mode)
    if iface_stat is not None:
        rec["iface_stats"] = iface_stat
    return rec


def run_docker(
    plan_path: Path = PLAN_DOCKER_PATH,
    out_dir: Path = DOCKER_RAW_DIR,
    quick: bool = False,
    start_delay: float = 1.5,
) -> Path:
    """使用 docker-client:latest 執行環境 A（12 對容器與 netem 限速測試）。"""
    plan_path = Path(plan_path)
    if not plan_path.is_file():
        raise FileNotFoundError(f"找不到 Docker plan 檔：{plan_path}（請先執行 plan 子指令）")

    with plan_path.open("r", encoding="utf-8") as f:
        plan = json.load(f)

    dt = float(plan.get("dt", exp006.DT))
    theta = float(plan["theta"])
    combos = list(plan["combos"])

    conditions = [DOCKER_CONDITIONS[0]] if quick else list(DOCKER_CONDITIONS)
    repeats = 1 if quick else DOCKER_REPEATS
    if quick:
        combos = combos[:2]
        for c in combos:
            c["sizes"] = c["sizes"][:40]
            c["local_conf"] = c["local_conf"][:40]

    num_steps = len(combos[0]["sizes"]) if combos else 0
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    staging_plans_dir = out_dir / "_plans"
    staging_plans_dir.mkdir(parents=True, exist_ok=True)

    scripts_host = (REPO_ROOT / "scripts").resolve()
    src_host = (REPO_ROOT / "src").resolve()
    plans_host = staging_plans_dir.resolve()

    for c in combos:
        cid = int(c["id"])
        single_plan = {"dt": dt, "theta": theta, "combos": [c]}
        with (staging_plans_dir / f"combo_{cid}.json").open("w", encoding="utf-8") as pf:
            json.dump(single_plan, pf, ensure_ascii=False)

    print(
        f"[docker] 開始執行環境 A（quick={quick}, 條件數={len(conditions)}, "
        f"重複={repeats}, 組合數={len(combos)}, 步數={num_steps}）"
    )

    try:
        for bw, delay, loss in conditions:
            for rep in range(repeats):
                # 中斷後可接著跑：同一條件與重複的兩種做法都已完成才跳過
                stem = f"cond_bw{bw:g}_d{delay:g}_l{loss * 100:g}pct_rep{rep}"
                if not quick and all(
                    (out_dir / f"{stem}_{m}.json").is_file() for m in ("stream", "ondemand")
                ):
                    print(f"[docker] 已完成，跳過：{stem}")
                    continue
                print(
                    f"[docker] 條件 bw={bw:g}Mbps, delay={delay:g}ms, "
                    f"loss={loss * 100:g}%, rep={rep}"
                )
                try:
                    _cleanup_exp007_docker_resources()

                    client_ifaces: dict[int, str] = {}
                    for idx, combo in enumerate(combos):
                        net_name = f"exp007_net_{idx}"
                        srv_name = f"exp007_s_{idx}"
                        cli_name = f"exp007_c_{idx}"

                        _run_cmd(["docker", "network", "create", "--driver", "bridge", "--internal", net_name])
                        _run_cmd(
                            [
                                "docker",
                                "run",
                                "-d",
                                "--name",
                                srv_name,
                                "--network",
                                net_name,
                                "--network-alias",
                                "server",
                                "--cap-drop",
                                "ALL",
                                "--cap-add",
                                "NET_ADMIN",
                                "-v",
                                f"{scripts_host}:/app/scripts:ro",
                                "-v",
                                f"{src_host}:/app/src:ro",
                                DOCKER_IMAGE,
                                "python3",
                                "/app/scripts/real/camera_server.py",
                                "--host",
                                "0.0.0.0",
                                "--port",
                                "5007",
                            ]
                        )
                        _run_cmd(
                            [
                                "docker",
                                "run",
                                "-d",
                                "--name",
                                cli_name,
                                "--network",
                                net_name,
                                "--cap-drop",
                                "ALL",
                                "--cap-add",
                                "NET_ADMIN",
                                "-v",
                                f"{scripts_host}:/app/scripts:ro",
                                "-v",
                                f"{src_host}:/app/src:ro",
                                "-v",
                                f"{plans_host}:/plans:ro",
                                DOCKER_IMAGE,
                                "sleep",
                                "infinity",
                            ]
                        )

                    for idx in range(len(combos)):
                        srv_name = f"exp007_s_{idx}"
                        cli_name = f"exp007_c_{idx}"
                        _wait_container_server(cli_name)
                        srv_iface = _detect_container_iface(srv_name)
                        cli_iface = _detect_container_iface(cli_name)
                        client_ifaces[idx] = cli_iface
                        _prepare_and_apply_netem(srv_name, srv_iface, bw, delay, loss)
                        _prepare_and_apply_netem(cli_name, cli_iface, bw, delay, loss)

                    for mode in ("stream", "ondemand"):
                        # 每種做法開始前重設兩端佇列：低頻寬時前一輪 stream 留在佇列的
                        # 封包要很久才排完，會拖累下一輪，甚至讓連線逾時
                        for idx in range(len(combos)):
                            srv_name = f"exp007_s_{idx}"
                            _prepare_and_apply_netem(
                                srv_name, _detect_container_iface(srv_name), bw, delay, loss
                            )
                            _prepare_and_apply_netem(
                                f"exp007_c_{idx}", client_ifaces[idx], bw, delay, loss
                            )
                        mode_records: list[dict[str, Any]] = []
                        with ThreadPoolExecutor(max_workers=len(combos)) as pool:
                            futures = [
                                pool.submit(
                                    _run_docker_mode_for_pair,
                                    idx,
                                    int(combo["id"]),
                                    client_ifaces[idx],
                                    mode,
                                    start_delay,
                                )
                                for idx, combo in enumerate(combos)
                            ]
                            for fut in as_completed(futures):
                                mode_records.append(fut.result())

                        mode_records.sort(key=lambda r: int(r["id"]))
                        out_file = (
                            out_dir
                            / f"cond_bw{bw:g}_d{delay:g}_l{loss * 100:g}pct_rep{rep}_{mode}.json"
                        )
                        payload = {
                            "env": "docker",
                            "quick": quick,
                            "bandwidth_mbps": bw,
                            "delay_ms": delay,
                            "loss": loss,
                            "rep": rep,
                            "mode": mode,
                            "dt": dt,
                            "theta": theta,
                            "num_steps": num_steps,
                            "results": mode_records,
                        }
                        with out_file.open("w", encoding="utf-8") as f:
                            json.dump(payload, f, ensure_ascii=False, indent=2)
                        print(f"[docker] 已寫入：{out_file}")
                finally:
                    _cleanup_exp007_docker_resources()
    finally:
        _cleanup_exp007_docker_resources()
        if staging_plans_dir.exists():
            shutil.rmtree(staging_plans_dir, ignore_errors=True)

    return out_dir


# ---------------------------------------------------------------------------
# lan 子指令（環境 B：區域網路實體機實測，禁止寫入 IP）
# ---------------------------------------------------------------------------
def run_lan(
    host: str,
    port: int = 5007,
    plan_path: Path = PLAN_ALL_PATH,
    out_dir: Path = LAN_RAW_DIR,
    batch: int = 10,
    modes: list[str] | None = None,
    limit_combos: int | None = None,
    steps: int | None = None,
    iface: str | None = None,
    start_delay: float = 1.0,
) -> Path:
    """直接匯入 exp007_client 執行環境 B 測試；嚴禁把 IP 寫入任何輸出檔。"""
    plan_path = Path(plan_path)
    if not plan_path.is_file():
        raise FileNotFoundError(f"找不到 plan 檔：{plan_path}（請先執行 plan 子指令）")

    with plan_path.open("r", encoding="utf-8") as f:
        plan = json.load(f)

    combos = list(plan["combos"])
    if limit_combos is not None:
        combos = combos[: max(1, int(limit_combos))]
    if steps is not None:
        s_lim = max(1, int(steps))
        for c in combos:
            c["sizes"] = c["sizes"][:s_lim]
            c["local_conf"] = c["local_conf"][:s_lim]

    sub_plan = {
        "dt": float(plan.get("dt", exp006.DT)),
        "theta": float(plan["theta"]),
        "combos": combos,
    }
    run_modes = modes if modes is not None else ["stream", "ondemand"]
    num_steps = len(combos[0]["sizes"]) if combos else 0

    print(
        f"[lan] 開始執行環境 B（組合數={len(combos)}, 步數={num_steps}, "
        f"batch={batch}, modes={','.join(run_modes)}）"
    )
    # 每 batch 組存一個檔，中斷後重跑會跳過已完成的部分
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    step = max(1, int(batch))
    out_file = out_dir
    for start in range(0, len(combos), step):
        part_file = out_dir / f"lan_part_{start // step:02d}.json"
        if part_file.is_file():
            print(f"[lan] 已完成，跳過：{part_file.name}")
            continue
        chunk = combos[start : start + step]
        client_out = exp007_client.execute_plan(
            host=host,
            port=port,
            plan={**sub_plan, "combos": chunk},
            modes=run_modes,
            batch=step,
            iface=iface,
            start_delay=start_delay,
        )
        # 注意：不得把 host / IP 寫入輸出檔
        payload = {
            "env": "lan",
            "num_combos": len(chunk),
            "num_steps": num_steps,
            **client_out,
        }
        with part_file.open("w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        print(f"[lan] 已輸出結果：{part_file}")
    return out_file


# ---------------------------------------------------------------------------
# analyze 子指令（依 exp006 規則重算並產生 raw.csv 與 summary.md）
# ---------------------------------------------------------------------------
def _load_tables(tables_path: Path) -> dict[str, Any]:
    """讀取 plan 階段儲存的判斷表 .npz。"""
    if not tables_path.is_file():
        raise FileNotFoundError(f"找不到判斷表：{tables_path}（請先執行 plan 子指令）")
    with np.load(tables_path, allow_pickle=False) as z:
        return {k: z[k] for k in z.files}


def _compute_metrics_from_decisions(
    preds: np.ndarray,
    truth: np.ndarray,
    latencies: np.ndarray,
    decision_aois: list[float],
    total_bytes: int,
    expected_bytes: int,
    requests: int = 0,
    timeouts: int = 0,
    req_to_recv_ms: list[float] | None = None,
    late_steps: int = 0,
) -> dict[str, Any]:
    """依 exp006 的統計口徑計算單一組合單次執行的評估指標。"""
    correct_arr = preds == truth
    pos_mask = truth
    fn_count = int(np.sum(pos_mask & (~preds)))
    pos_count = int(np.sum(pos_mask))
    r2r = req_to_recv_ms if req_to_recv_ms is not None else []
    return {
        "preds": preds,
        "correct_arr": correct_arr,
        "accuracy": float(np.mean(correct_arr)),
        "miss_rate": float(fn_count / pos_count) if pos_count > 0 else float("nan"),
        "total_bytes": int(total_bytes),
        "expected_bytes": int(expected_bytes),
        "MB_sent": float(total_bytes) / 1e6,
        "expected_MB": float(expected_bytes) / 1e6,
        "latency_mean_ms": 1000.0 * float(np.mean(latencies)),
        "latency_p95_ms": 1000.0 * float(np.percentile(latencies, 95)),
        "decision_aoi_mean_ms": 1000.0 * float(np.mean(decision_aois)) if decision_aois else float("nan"),
        "decision_aoi_p95_ms": 1000.0 * float(np.percentile(decision_aois, 95)) if decision_aois else float("nan"),
        "requests": int(requests),
        "timeouts": int(timeouts),
        "req_to_recv_mean_ms": float(np.mean(r2r)) if r2r else float("nan"),
        "req_to_recv_p95_ms": float(np.percentile(r2r, 95)) if r2r else float("nan"),
        "late_steps": int(late_steps),
    }


def _replay_local(
    lp: np.ndarray,
    truth: np.ndarray,
    dt: float = exp006.DT,
) -> dict[str, Any]:
    """計算 local 基線指標（規則與 exp006.simulate_single_run 完全一致）。"""
    del dt
    T = len(truth)
    preds = lp[:T].copy()
    latencies = np.full(T, exp006.PROC_TIME, dtype=np.float64)
    return _compute_metrics_from_decisions(preds, truth[:T], latencies, [], 0, 0)


def _replay_stream_variants(
    arrival_times: list[float | None],
    rx_bytes: int,
    expected_bytes: int,
    lp: np.ndarray,
    lc: np.ndarray,
    rp: np.ndarray,
    rc: np.ndarray,
    truth: np.ndarray,
    theta: float,
    dt: float = exp006.DT,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """依 stream 抵達時間同時計算 stream 與 stream_wait 兩套指標（對齊 exp006）。"""
    T = min(len(arrival_times), len(truth))
    arrivals = np.array(
        [float("inf") if (v is None or math.isnan(float(v))) else float(v) for v in arrival_times[:T]],
        dtype=np.float64,
    )

    preds_st = np.empty(T, dtype=bool)
    lat_st = np.empty(T, dtype=np.float64)
    aoi_st: list[float] = []

    preds_sw = np.empty(T, dtype=bool)
    lat_sw = np.empty(T, dtype=np.float64)
    aoi_sw: list[float] = []

    scan_proc = 0
    newest_proc = -1
    scan_wait = 0
    newest_wait = -1

    for t in range(T):
        now = t * dt
        t_local_done = now + exp006.PROC_TIME

        while scan_proc <= t and arrivals[scan_proc] <= t_local_done:
            newest_proc = scan_proc
            scan_proc += 1

        lp_t = bool(lp[t])
        lc_t = float(lc[t])
        if lc_t >= theta:
            preds_st[t] = lp_t
            lat_st[t] = exp006.PROC_TIME
            preds_sw[t] = lp_t
            lat_sw[t] = exp006.PROC_TIME
            continue

        # stream
        if newest_proc >= 0:
            rp_v = bool(rp[newest_proc])
            rc_v = float(rc[newest_proc])
            preds_st[t] = rp_v if rc_v >= lc_t else lp_t
            lat_st[t] = 2.0 * exp006.PROC_TIME
            aoi_st.append((now + 2.0 * exp006.PROC_TIME) - newest_proc * dt)
        else:
            preds_st[t] = lp_t
            lat_st[t] = exp006.PROC_TIME

        # stream_wait
        arr_k = float(arrivals[t])
        deadline = now + exp006.TIMEOUT
        if arr_k <= t_local_done:
            rp_v = bool(rp[t])
            rc_v = float(rc[t])
            preds_sw[t] = rp_v if rc_v >= lc_t else lp_t
            lat_sw[t] = 2.0 * exp006.PROC_TIME
            aoi_sw.append((now + 2.0 * exp006.PROC_TIME) - now)
        elif arr_k <= deadline:
            rp_v = bool(rp[t])
            rc_v = float(rc[t])
            preds_sw[t] = rp_v if rc_v >= lc_t else lp_t
            comp_t = arr_k + exp006.PROC_TIME
            lat_sw[t] = comp_t - now
            aoi_sw.append(comp_t - now)
        else:
            while scan_wait <= t and arrivals[scan_wait] <= deadline:
                newest_wait = scan_wait
                scan_wait += 1
            if newest_wait >= 0:
                rp_v = bool(rp[newest_wait])
                rc_v = float(rc[newest_wait])
                preds_sw[t] = rp_v if rc_v >= lc_t else lp_t
                comp_t = deadline + exp006.PROC_TIME
                lat_sw[t] = comp_t - now
                aoi_sw.append(comp_t - newest_wait * dt)
            else:
                preds_sw[t] = lp_t
                lat_sw[t] = exp006.TIMEOUT

    res_st = _compute_metrics_from_decisions(
        preds_st, truth[:T], lat_st, aoi_st, rx_bytes, expected_bytes
    )
    res_sw = _compute_metrics_from_decisions(
        preds_sw, truth[:T], lat_sw, aoi_sw, rx_bytes, expected_bytes
    )
    return res_st, res_sw


def _replay_ondemand(
    record: dict[str, Any],
    lp: np.ndarray,
    lc: np.ndarray,
    rp: np.ndarray,
    rc: np.ndarray,
    truth: np.ndarray,
    dt: float = exp006.DT,
) -> dict[str, Any]:
    """依 ondemand 實測紀錄與判斷表計算指標（採用規則對齊 exp006）。"""
    steps: list[dict[str, Any]] = record["steps"]
    T = min(len(steps), len(truth))
    preds = np.empty(T, dtype=bool)
    latencies = np.empty(T, dtype=np.float64)
    decision_aois: list[float] = []
    req_to_recv_ms: list[float] = []

    for t in range(T):
        st = steps[t]
        now = t * dt
        action = st["action"]
        cap_k = st.get("cap_k")
        lp_t = bool(lp[t])
        lc_t = float(lc[t])

        if action == "reuse" and cap_k is not None:
            ck = int(cap_k)
            rp_v = bool(rp[ck])
            rc_v = float(rc[ck])
            preds[t] = rp_v if rc_v >= lc_t else lp_t
            latencies[t] = exp006.PROC_TIME
            decision_aois.append((now + exp006.PROC_TIME) - ck * dt)
        elif action == "request_ok" and cap_k is not None:
            ck = int(cap_k)
            rp_v = bool(rp[ck])
            rc_v = float(rc[ck])
            preds[t] = rp_v if rc_v >= lc_t else lp_t
            arr_t = st.get("arrival_time")
            req_t = st.get("request_time")
            if arr_t is not None:
                comp_t = float(arr_t) + exp006.PROC_TIME
                latencies[t] = max(exp006.PROC_TIME, comp_t - now)
                decision_aois.append(comp_t - ck * dt)
                if req_t is not None:
                    req_to_recv_ms.append(1000.0 * (float(arr_t) - float(req_t)))
            else:
                comp_t = float(st["completion_time"])
                latencies[t] = max(exp006.PROC_TIME, comp_t - now)
                decision_aois.append(comp_t - ck * dt)
        elif action == "request_timeout":
            preds[t] = lp_t
            latencies[t] = exp006.TIMEOUT
        else:  # local / none
            preds[t] = lp_t
            latencies[t] = exp006.PROC_TIME

    tx_bytes = int(record["tx_bytes"])
    rx_bytes = int(record["rx_bytes"])
    return _compute_metrics_from_decisions(
        preds=preds,
        truth=truth[:T],
        latencies=latencies,
        decision_aois=decision_aois,
        total_bytes=tx_bytes + rx_bytes,
        expected_bytes=tx_bytes + rx_bytes,
        requests=int(record["requests"]),
        timeouts=int(record["timeouts"]),
        req_to_recv_ms=req_to_recv_ms,
        late_steps=int(record.get("late_steps", 0)),
    )


def _mbb_verdict(
    step_correct_stream: np.ndarray,
    step_correct_ondemand: np.ndarray,
    st_bytes_mean: float,
    od_bytes_mean: float,
    total_requests: float,
    total_timeouts: float,
) -> dict[str, Any]:
    """使用 exp006 的 MBB 與判定函式計算假設判定結果。"""
    diff_pp = 100.0 * np.mean(
        step_correct_stream.astype(float) - step_correct_ondemand.astype(float), axis=(0, 1)
    )
    block_len = min(exp006.MBB_BLOCK_LEN, len(diff_pp))
    mean_drop_pp, ci_low_pp, ci_high_pp = exp006.moving_block_bootstrap_ci(
        diff_pp, block_len=block_len
    )
    red_pct = (
        100.0 * (st_bytes_mean - od_bytes_mean) / st_bytes_mean
        if st_bytes_mean > 0.0
        else 0.0
    )
    verdict = exp006.judge_verdict(red_pct, mean_drop_pp, ci_high_pp)
    if total_requests > 0 and abs(total_timeouts - total_requests) < 1e-9:
        verdict = f"{verdict}（請求無效）"
    return {
        "stream_acc": float(np.mean(step_correct_stream)),
        "ondemand_acc": float(np.mean(step_correct_ondemand)),
        "bytes_reduction_pct": red_pct,
        "mean_drop_pp": mean_drop_pp,
        "ci_low_pp": ci_low_pp,
        "ci_high_pp": ci_high_pp,
        "verdict": verdict,
    }


def _simulate_exp006_condition(
    tables: dict[str, Any],
    combo_ids: list[int],
    bw: float,
    delay: float,
    loss: float,
    num_steps: int,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, Any]]:
    """用 exp006.simulate_single_run 對同組合同條件產生模擬對照。"""
    theta = float(tables["theta"])
    start_idx = int(tables["start_idx"])
    seeds = [exp006.SEEDS[0]] if loss == 0.0 else list(exp006.SEEDS)

    strat_rows: dict[str, list[dict[str, Any]]] = {s: [] for s in EVAL_STRATEGIES}
    step_corr_st = np.zeros((len(seeds), len(combo_ids), num_steps), dtype=np.float64)
    step_corr_od = np.zeros((len(seeds), len(combo_ids), num_steps), dtype=np.float64)
    st_bytes_list: list[int] = []
    od_bytes_list: list[int] = []
    od_reqs_total = 0.0
    od_tos_total = 0.0

    for c_idx, cid in enumerate(combo_ids):
        lp = tables["local_pred"][cid, :num_steps]
        lc = tables["local_conf"][cid, :num_steps]
        rp = tables["remote_pred"][cid, :num_steps]
        rc = tables["remote_conf"][cid, :num_steps]
        fb = tables["frame_bytes"][cid, :num_steps]
        tr = tables["truth"][cid, :num_steps]

        for strat in EVAL_STRATEGIES:
            run_seeds = [exp006.SEEDS[0]] if (loss == 0.0 or strat == "local") else list(exp006.SEEDS)
            seed_res = [
                exp006.simulate_single_run(
                    strategy=strat,
                    local_pred=lp,
                    local_conf=lc,
                    remote_pred=rp,
                    remote_conf=rc,
                    frame_bytes=fb,
                    truth=tr,
                    bandwidth_mbps=bw,
                    delay_ms=delay,
                    loss=loss,
                    theta=theta,
                    start_idx=start_idx,
                    seed=s,
                )
                for s in run_seeds
            ]
            if strat == "stream":
                for s_idx in range(len(seeds)):
                    res = seed_res[s_idx] if s_idx < len(seed_res) else seed_res[0]
                    step_corr_st[s_idx, c_idx] = res["correct_arr"]
                    st_bytes_list.append(int(res["total_bytes"]))
            elif strat == "ondemand":
                for s_idx in range(len(seeds)):
                    res = seed_res[s_idx] if s_idx < len(seed_res) else seed_res[0]
                    step_corr_od[s_idx, c_idx] = res["correct_arr"]
                    od_bytes_list.append(int(res["total_bytes"]))
                    od_reqs_total += float(res["requests"])
                    od_tos_total += float(res["timeouts"])

            strat_rows[strat].append(
                {
                    "source": "sim",
                    "bandwidth_mbps": bw,
                    "delay_ms": delay,
                    "loss": loss,
                    "rep": -1,
                    "strategy": strat,
                    "combo_id": cid,
                    "region_idx": int(tables["region_idx"][cid]),
                    "mobile_view": int(tables["mobile_view"][cid]),
                    "partner_view": int(tables["partner_view"][cid]),
                    "accuracy": exp006._safe_nanmean([r["accuracy"] for r in seed_res]),
                    "miss_rate": exp006._safe_nanmean([r["miss_rate"] for r in seed_res]),
                    "total_bytes": exp006._safe_nanmean([r["total_bytes"] for r in seed_res]),
                    "expected_bytes": exp006._safe_nanmean([r["total_bytes"] for r in seed_res]),
                    "MB_sent": exp006._safe_nanmean([r["total_bytes"] / 1e6 for r in seed_res]),
                    "expected_MB": exp006._safe_nanmean([r["total_bytes"] / 1e6 for r in seed_res]),
                    "requests": exp006._safe_nanmean([r["requests"] for r in seed_res]),
                    "timeouts": exp006._safe_nanmean([r["timeouts"] for r in seed_res]),
                    "req_to_recv_mean_ms": float("nan"),
                    "req_to_recv_p95_ms": float("nan"),
                    "latency_mean_ms": exp006._safe_nanmean([r["latency_mean_ms"] for r in seed_res]),
                    "latency_p95_ms": exp006._safe_nanmean([r["latency_p95_ms"] for r in seed_res]),
                    "decision_aoi_mean_ms": exp006._safe_nanmean([r["decision_aoi_mean_ms"] for r in seed_res]),
                    "decision_aoi_p95_ms": exp006._safe_nanmean([r["decision_aoi_p95_ms"] for r in seed_res]),
                    "late_steps": 0,
                }
            )

    verdict_info = _mbb_verdict(
        step_correct_stream=step_corr_st,
        step_correct_ondemand=step_corr_od,
        st_bytes_mean=float(np.mean(st_bytes_list)) if st_bytes_list else 0.0,
        od_bytes_mean=float(np.mean(od_bytes_list)) if od_bytes_list else 0.0,
        total_requests=od_reqs_total,
        total_timeouts=od_tos_total,
    )
    return strat_rows, verdict_info


def _make_raw_row(
    source: str,
    bw: float,
    delay: float,
    loss: float,
    rep: int,
    strat: str,
    cid: int,
    tables: dict[str, Any],
    res: dict[str, Any],
) -> dict[str, Any]:
    """將單次結果轉為 raw.csv 的資料列。"""
    return {
        "source": source,
        "bandwidth_mbps": bw,
        "delay_ms": delay,
        "loss": loss,
        "rep": rep,
        "strategy": strat,
        "combo_id": cid,
        "region_idx": int(tables["region_idx"][cid]),
        "mobile_view": int(tables["mobile_view"][cid]),
        "partner_view": int(tables["partner_view"][cid]),
        "accuracy": res["accuracy"],
        "miss_rate": res["miss_rate"],
        "total_bytes": res["total_bytes"],
        "expected_bytes": res["expected_bytes"],
        "MB_sent": res["MB_sent"],
        "expected_MB": res["expected_MB"],
        "requests": res["requests"],
        "timeouts": res["timeouts"],
        "req_to_recv_mean_ms": res["req_to_recv_mean_ms"],
        "req_to_recv_p95_ms": res["req_to_recv_p95_ms"],
        "latency_mean_ms": res["latency_mean_ms"],
        "latency_p95_ms": res["latency_p95_ms"],
        "decision_aoi_mean_ms": res["decision_aoi_mean_ms"],
        "decision_aoi_p95_ms": res["decision_aoi_p95_ms"],
        "late_steps": res["late_steps"],
    }


def _agg_str(rows: list[dict[str, Any]], key: str, fmt: str = ".3f", suffix: str = "") -> str:
    """對多筆列取安全平均並格式化。"""
    val = exp006._safe_nanmean([float(r[key]) for r in rows])
    return exp006._fmt_num(val, fmt=fmt, suffix=suffix)


def run_analyze(
    tables_path: Path = TABLES_NPZ_PATH,
    docker_dir: Path = DOCKER_RAW_DIR,
    lan_dir: Path = LAN_RAW_DIR,
    out_dir: Path = RESULTS_DIR,
) -> tuple[Path | None, Path]:
    """分析 Docker 與 LAN 實測紀錄，輸出 results/exp007/raw.csv 與 summary.md。"""
    tables = _load_tables(Path(tables_path))
    theta = float(tables["theta"])
    dt = float(tables["dt"])

    raw_rows: list[dict[str, Any]] = []
    md_lines: list[str] = [
        "# exp007 真實 TCP 封包重播結果摘要",
        "",
        f"- 判斷參數：`tau={float(tables['tau'])}`、`margin={float(tables['margin'])}`、`theta={theta}`、`dt={dt}`",
    ]

    # ------------------------------------------------------------------
    # 環境 A：Docker 限速實測與 exp006 模擬對照
    # ------------------------------------------------------------------
    docker_files = sorted(
        p for p in Path(docker_dir).glob("*.json") if p.is_file()
    ) if Path(docker_dir).is_dir() else []

    if docker_files:
        # 依 (bw, delay, loss) -> rep -> mode 整理檔案
        docker_groups: dict[tuple[float, float, float], dict[int, dict[str, dict[str, Any]]]] = {}
        for df in docker_files:
            with df.open("r", encoding="utf-8") as f:
                data = json.load(f)
            cond = (
                float(data["bandwidth_mbps"]),
                float(data["delay_ms"]),
                float(data["loss"]),
            )
            rep = int(data["rep"])
            mode = str(data["mode"])
            docker_groups.setdefault(cond, {}).setdefault(rep, {})[mode] = data

        md_lines.extend(
            [
                "",
                "## 環境 A：Docker 限速實測 vs exp006 模擬對照",
                "",
                "| 頻寬 Mbps | 延遲 ms | 遺失 | 來源 | 做法 | 正確率 | 漏判率 | 實收 MB | 應送 MB | 請求數 | 超時數 | 請求到收完平均 ms | 請求到收完 P95 ms | 決策 AoI 平均 ms | 決策 AoI P95 ms |",
                "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
            ]
        )
        verdict_table_lines: list[str] = [
            "",
            "### 環境 A 假設判定對照表（`ondemand` vs `stream`）",
            "",
            "| 頻寬 Mbps | 延遲 ms | 遺失 | 來源 | `stream` 正確率 | `ondemand` 正確率 | 流量減少 % | 平均下降 (pp) | 95% 信賴區間 (pp) | 判定 |",
            "|---|---|---|---|---|---|---|---|---|---|",
        ]
        nic_table_lines: list[str] = []

        for cond in sorted(docker_groups.keys()):
            bw, delay, loss = cond
            reps_dict = docker_groups[cond]
            rep_ids = sorted(reps_dict.keys())

            # 取第一筆有效資料確認實際步數與組合清單
            sample_rep = reps_dict[rep_ids[0]]
            sample_mode_data = sample_rep.get("stream") or sample_rep.get("ondemand")
            assert sample_mode_data is not None
            combo_ids = sorted(int(r["id"]) for r in sample_mode_data["results"])
            num_steps = int(sample_mode_data["num_steps"])

            real_by_strat: dict[str, list[dict[str, Any]]] = {s: [] for s in EVAL_STRATEGIES}
            paired_st_corr: list[np.ndarray] = []
            paired_od_corr: list[np.ndarray] = []
            st_bytes_list: list[int] = []
            od_bytes_list: list[int] = []
            od_reqs_total = 0.0
            od_tos_total = 0.0
            nic_stats_by_mode: dict[str, list[dict[str, int]]] = {"stream": [], "ondemand": []}

            for rep in rep_ids:
                rep_modes = reps_dict[rep]
                st_data = rep_modes.get("stream")
                od_data = rep_modes.get("ondemand")
                st_by_cid = {int(r["id"]): r for r in st_data["results"]} if st_data else {}
                od_by_cid = {int(r["id"]): r for r in od_data["results"]} if od_data else {}

                for cid in combo_ids:
                    lp = tables["local_pred"][cid, :num_steps]
                    lc = tables["local_conf"][cid, :num_steps]
                    rp = tables["remote_pred"][cid, :num_steps]
                    rc = tables["remote_conf"][cid, :num_steps]
                    tr = tables["truth"][cid, :num_steps]

                    res_local = _replay_local(lp, tr, dt=dt)
                    row_l = _make_raw_row("docker", bw, delay, loss, rep, "local", cid, tables, res_local)
                    real_by_strat["local"].append(row_l)
                    raw_rows.append(row_l)

                    res_st_cur: dict[str, Any] | None = None
                    res_od_cur: dict[str, Any] | None = None

                    if cid in st_by_cid:
                        st_rec = st_by_cid[cid]
                        if "iface_stats" in st_rec:
                            nic_stats_by_mode["stream"].append(st_rec["iface_stats"])
                        res_st_cur, res_sw = _replay_stream_variants(
                            arrival_times=st_rec["arrival_times"],
                            rx_bytes=int(st_rec["rx_bytes"]),
                            expected_bytes=int(st_rec["expected_bytes"]),
                            lp=lp,
                            lc=lc,
                            rp=rp,
                            rc=rc,
                            truth=tr,
                            theta=theta,
                            dt=dt,
                        )
                        row_st = _make_raw_row("docker", bw, delay, loss, rep, "stream", cid, tables, res_st_cur)
                        row_sw = _make_raw_row("docker", bw, delay, loss, rep, "stream_wait", cid, tables, res_sw)
                        real_by_strat["stream"].append(row_st)
                        real_by_strat["stream_wait"].append(row_sw)
                        raw_rows.extend([row_st, row_sw])

                    if cid in od_by_cid:
                        od_rec = od_by_cid[cid]
                        if "iface_stats" in od_rec:
                            nic_stats_by_mode["ondemand"].append(od_rec["iface_stats"])
                        res_od_cur = _replay_ondemand(
                            record=od_rec, lp=lp, lc=lc, rp=rp, rc=rc, truth=tr, dt=dt
                        )
                        row_od = _make_raw_row("docker", bw, delay, loss, rep, "ondemand", cid, tables, res_od_cur)
                        real_by_strat["ondemand"].append(row_od)
                        raw_rows.append(row_od)

                    if res_st_cur is not None and res_od_cur is not None:
                        paired_st_corr.append(res_st_cur["correct_arr"])
                        paired_od_corr.append(res_od_cur["correct_arr"])
                        st_bytes_list.append(int(res_st_cur["total_bytes"]))
                        od_bytes_list.append(int(res_od_cur["total_bytes"]))
                        od_reqs_total += float(res_od_cur["requests"])
                        od_tos_total += float(res_od_cur["timeouts"])

            sim_by_strat, sim_verdict = _simulate_exp006_condition(
                tables=tables,
                combo_ids=combo_ids,
                bw=bw,
                delay=delay,
                loss=loss,
                num_steps=num_steps,
            )
            for s in EVAL_STRATEGIES:
                raw_rows.extend(sim_by_strat[s])

            for src_label, grp in (("Docker實測", real_by_strat), ("exp006模擬", sim_by_strat)):
                for s in EVAL_STRATEGIES:
                    rs = grp[s]
                    if not rs:
                        continue
                    md_lines.append(
                        f"| {bw:g} | {delay:g} | {loss * 100:g}% | {src_label} | {s} | "
                        f"{_agg_str(rs, 'accuracy')} | {_agg_str(rs, 'miss_rate')} | "
                        f"{_agg_str(rs, 'MB_sent', '.2f')} | {_agg_str(rs, 'expected_MB', '.2f')} | "
                        f"{_agg_str(rs, 'requests', '.1f')} | {_agg_str(rs, 'timeouts', '.1f')} | "
                        f"{_agg_str(rs, 'req_to_recv_mean_ms', '.1f')} | {_agg_str(rs, 'req_to_recv_p95_ms', '.1f')} | "
                        f"{_agg_str(rs, 'decision_aoi_mean_ms', '.1f')} | {_agg_str(rs, 'decision_aoi_p95_ms', '.1f')} |"
                    )

            if paired_st_corr and paired_od_corr:
                step_corr_st = np.stack(paired_st_corr, axis=0)[None, :, :]
                step_corr_od = np.stack(paired_od_corr, axis=0)[None, :, :]
                real_verdict = _mbb_verdict(
                    step_correct_stream=step_corr_st,
                    step_correct_ondemand=step_corr_od,
                    st_bytes_mean=float(np.mean(st_bytes_list)),
                    od_bytes_mean=float(np.mean(od_bytes_list)),
                    total_requests=od_reqs_total,
                    total_timeouts=od_tos_total,
                )
                for src_label, vr in (("Docker實測", real_verdict), ("exp006模擬", sim_verdict)):
                    verdict_table_lines.append(
                        f"| {bw:g} | {delay:g} | {loss * 100:g}% | {src_label} | "
                        f"{vr['stream_acc']:.3f} | {vr['ondemand_acc']:.3f} | "
                        f"{vr['bytes_reduction_pct']:.1f}% | {vr['mean_drop_pp']:+.2f} | "
                        f"[{vr['ci_low_pp']:+.2f}, {vr['ci_high_pp']:+.2f}] | {vr['verdict']} |"
                    )

            for mode_name, app_rows in (("stream", real_by_strat["stream"]), ("ondemand", real_by_strat["ondemand"])):
                nic_list = nic_stats_by_mode[mode_name]
                if nic_list and app_rows:
                    app_mb = exp006._safe_nanmean([float(r["MB_sent"]) for r in app_rows])
                    rx_mb = float(np.mean([n["rx_bytes"] / 1e6 for n in nic_list]))
                    tx_mb = float(np.mean([n["tx_bytes"] / 1e6 for n in nic_list]))
                    tot_mb = float(np.mean([n["total_bytes"] / 1e6 for n in nic_list]))
                    ratio = tot_mb / app_mb if app_mb > 0 else float("nan")
                    nic_table_lines.append(
                        f"| {bw:g} | {delay:g} | {loss * 100:g}% | {mode_name} | "
                        f"{app_mb:.2f} | {rx_mb:.2f} | {tx_mb:.2f} | {tot_mb:.2f} | "
                        f"{exp006._fmt_num(ratio, '.2f', 'x')} |"
                    )

        md_lines.extend(verdict_table_lines)
        if nic_table_lines:
            md_lines.extend(
                [
                    "",
                    "### 環境 A 網卡實際位元組比較（每組平均 MB，含標頭與重送）",
                    "",
                    "| 頻寬 Mbps | 延遲 ms | 遺失 | 模式 | 應用層 MB | 網卡 RX MB | 網卡 TX MB | 網卡總計 MB | 網卡/應用層倍率 |",
                    "|---|---|---|---|---|---|---|---|---|",
                    *nic_table_lines,
                ]
            )

    # ------------------------------------------------------------------
    # 環境 B：區域網路實測
    # ------------------------------------------------------------------
    lan_files = sorted(
        p for p in Path(lan_dir).glob("*.json") if p.is_file()
    ) if Path(lan_dir).is_dir() else []

    if lan_files:
        lan_by_strat: dict[str, list[dict[str, Any]]] = {s: [] for s in EVAL_STRATEGIES}
        lan_nic_records: list[tuple[str, dict[str, int], int]] = []
        st_corr_list: list[np.ndarray] = []
        od_corr_list: list[np.ndarray] = []
        st_bytes_lan: list[int] = []
        od_bytes_lan: list[int] = []
        od_reqs_lan = 0.0
        od_tos_lan = 0.0

        for lf in lan_files:
            with lf.open("r", encoding="utf-8") as f:
                data = json.load(f)
            results = data.get("results", [])
            st_by_cid = {int(r["id"]): r for r in results if r.get("mode") == "stream"}
            od_by_cid = {int(r["id"]): r for r in results if r.get("mode") == "ondemand"}
            combo_ids = sorted(set(st_by_cid.keys()) | set(od_by_cid.keys()))
            if not combo_ids:
                continue

            iface_stats = data.get("iface_stats", {})
            for mode_name in ("stream", "ondemand"):
                if mode_name in iface_stats:
                    lan_nic_records.append((mode_name, iface_stats[mode_name], len(combo_ids)))

            for cid in combo_ids:
                sample_rec = st_by_cid.get(cid) or od_by_cid.get(cid)
                assert sample_rec is not None
                t_len = (
                    len(sample_rec["arrival_times"])
                    if "arrival_times" in sample_rec
                    else len(sample_rec["steps"])
                )
                lp = tables["local_pred"][cid, :t_len]
                lc = tables["local_conf"][cid, :t_len]
                rp = tables["remote_pred"][cid, :t_len]
                rc = tables["remote_conf"][cid, :t_len]
                tr = tables["truth"][cid, :t_len]

                res_l = _replay_local(lp, tr, dt=dt)
                row_l = _make_raw_row("lan", 0.0, 0.0, 0.0, 0, "local", cid, tables, res_l)
                lan_by_strat["local"].append(row_l)
                raw_rows.append(row_l)

                if cid in st_by_cid:
                    st_rec = st_by_cid[cid]
                    res_st, res_sw = _replay_stream_variants(
                        arrival_times=st_rec["arrival_times"],
                        rx_bytes=int(st_rec["rx_bytes"]),
                        expected_bytes=int(st_rec["expected_bytes"]),
                        lp=lp,
                        lc=lc,
                        rp=rp,
                        rc=rc,
                        truth=tr,
                        theta=theta,
                        dt=dt,
                    )
                    row_st = _make_raw_row("lan", 0.0, 0.0, 0.0, 0, "stream", cid, tables, res_st)
                    row_sw = _make_raw_row("lan", 0.0, 0.0, 0.0, 0, "stream_wait", cid, tables, res_sw)
                    lan_by_strat["stream"].append(row_st)
                    lan_by_strat["stream_wait"].append(row_sw)
                    raw_rows.extend([row_st, row_sw])
                    st_corr_list.append(res_st["correct_arr"])
                    st_bytes_lan.append(int(res_st["total_bytes"]))

                if cid in od_by_cid:
                    od_rec = od_by_cid[cid]
                    res_od = _replay_ondemand(
                        record=od_rec, lp=lp, lc=lc, rp=rp, rc=rc, truth=tr, dt=dt
                    )
                    row_od = _make_raw_row("lan", 0.0, 0.0, 0.0, 0, "ondemand", cid, tables, res_od)
                    lan_by_strat["ondemand"].append(row_od)
                    raw_rows.append(row_od)
                    od_corr_list.append(res_od["correct_arr"])
                    od_bytes_lan.append(int(res_od["total_bytes"]))
                    od_reqs_lan += float(res_od["requests"])
                    od_tos_lan += float(res_od["timeouts"])

        md_lines.extend(
            [
                "",
                "## 環境 B：區域網路實測結果",
                "",
                "| 做法 | 組合數 | 正確率 | 漏判率 | 實收 MB | 應送 MB | 請求數 | 超時數 | 請求到收完平均 ms | 請求到收完 P95 ms | 決策 AoI 平均 ms | 決策 AoI P95 ms |",
                "|---|---|---|---|---|---|---|---|---|---|---|---|",
            ]
        )
        for s in EVAL_STRATEGIES:
            rs = lan_by_strat[s]
            if not rs:
                continue
            md_lines.append(
                f"| {s} | {len(rs)} | "
                f"{_agg_str(rs, 'accuracy')} | {_agg_str(rs, 'miss_rate')} | "
                f"{_agg_str(rs, 'MB_sent', '.2f')} | {_agg_str(rs, 'expected_MB', '.2f')} | "
                f"{_agg_str(rs, 'requests', '.1f')} | {_agg_str(rs, 'timeouts', '.1f')} | "
                f"{_agg_str(rs, 'req_to_recv_mean_ms', '.1f')} | {_agg_str(rs, 'req_to_recv_p95_ms', '.1f')} | "
                f"{_agg_str(rs, 'decision_aoi_mean_ms', '.1f')} | {_agg_str(rs, 'decision_aoi_p95_ms', '.1f')} |"
            )

        if st_corr_list and od_corr_list and len(st_corr_list) == len(od_corr_list):
            min_t = min(min(len(a) for a in st_corr_list), min(len(a) for a in od_corr_list))
            st_mat = np.stack([a[:min_t] for a in st_corr_list], axis=0)[None, :, :]
            od_mat = np.stack([a[:min_t] for a in od_corr_list], axis=0)[None, :, :]
            lan_verdict = _mbb_verdict(
                step_correct_stream=st_mat,
                step_correct_ondemand=od_mat,
                st_bytes_mean=float(np.mean(st_bytes_lan)),
                od_bytes_mean=float(np.mean(od_bytes_lan)),
                total_requests=od_reqs_lan,
                total_timeouts=od_tos_lan,
            )
            md_lines.extend(
                [
                    "",
                    "### 環境 B 假設判定表（`ondemand` vs `stream`）",
                    "",
                    "| `stream` 正確率 | `ondemand` 正確率 | 流量減少 % | 平均下降 (pp) | 95% 信賴區間 (pp) | 判定 |",
                    "|---|---|---|---|---|---|",
                    f"| {lan_verdict['stream_acc']:.3f} | {lan_verdict['ondemand_acc']:.3f} | "
                    f"{lan_verdict['bytes_reduction_pct']:.1f}% | {lan_verdict['mean_drop_pp']:+.2f} | "
                    f"[{lan_verdict['ci_low_pp']:+.2f}, {lan_verdict['ci_high_pp']:+.2f}] | {lan_verdict['verdict']} |",
                ]
            )

        if lan_nic_records:
            md_lines.extend(
                [
                    "",
                    "### 環境 B 網卡實際位元組比較（每組平均 MB）",
                    "",
                    "| 模式 | 應用層 MB | 網卡 RX MB | 網卡 TX MB | 網卡總計 MB | 網卡/應用層倍率 |",
                    "|---|---|---|---|---|---|",
                ]
            )
            for mode_name, n_stat, n_combos in lan_nic_records:
                app_rows = lan_by_strat[mode_name]
                app_mb = exp006._safe_nanmean([float(r["MB_sent"]) for r in app_rows]) if app_rows else float("nan")
                rx_mb = float(n_stat["rx_bytes"]) / 1e6 / max(1, n_combos)
                tx_mb = float(n_stat["tx_bytes"]) / 1e6 / max(1, n_combos)
                tot_mb = float(n_stat["total_bytes"]) / 1e6 / max(1, n_combos)
                ratio = tot_mb / app_mb if (not math.isnan(app_mb) and app_mb > 0) else float("nan")
                md_lines.append(
                    f"| {mode_name} | {exp006._fmt_num(app_mb, '.2f')} | "
                    f"{rx_mb:.2f} | {tx_mb:.2f} | {tot_mb:.2f} | {exp006._fmt_num(ratio, '.2f', 'x')} |"
                )

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    raw_path: Path | None = out_dir / "raw.csv"
    if raw_rows:
        with raw_path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(raw_rows[0].keys()))
            writer.writeheader()
            writer.writerows(raw_rows)
    else:
        raw_path = None
        md_lines.extend(["", "（尚無 Docker 或 LAN 實測資料可供分析。）"])

    summary_path = out_dir / "summary.md"
    with summary_path.open("w", encoding="utf-8") as f:
        f.write("\n".join(md_lines) + "\n")

    print(f"[analyze] 已輸出：{summary_path}" + (f" 與 {raw_path}" if raw_path else ""))
    return raw_path, summary_path


# ---------------------------------------------------------------------------
# 命令列介面
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    """建立 plan / docker / lan / analyze 子指令解析器。"""
    ap = argparse.ArgumentParser(description="exp007 真實 TCP 封包重播主控與分析")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_plan = sub.add_parser("plan", help="產生 plan_all.json、plan_docker.json 與判斷表 npz")
    p_plan.add_argument("--root", type=Path, default=exp006.DEFAULT_ROOT)
    p_plan.add_argument("--formal-cache", type=Path, default=exp006.DEFAULT_FORMAL_CACHE)
    p_plan.add_argument("--geom-cache", type=Path, default=exp006.DEFAULT_GEOM_CACHE)
    p_plan.add_argument("--params", type=Path, default=exp006.DEFAULT_OUT / "params.json")
    p_plan.add_argument("--out-dir", type=Path, default=RAW_DIR)

    p_doc = sub.add_parser("docker", help="使用 docker-client:latest 執行環境 A 實驗")
    p_doc.add_argument("--plan", type=Path, default=PLAN_DOCKER_PATH)
    p_doc.add_argument("--out-dir", type=Path, default=DOCKER_RAW_DIR)
    p_doc.add_argument("--quick", action="store_true", help="僅跑 1 條件、1 次、2 組、40 步")
    p_doc.add_argument("--start-delay", type=float, default=1.5)

    p_lan = sub.add_parser("lan", help="匯入 exp007_client 執行環境 B 實驗")
    p_lan.add_argument("--host", required=True, help="camera_server 位址（不會寫入輸出檔）")
    p_lan.add_argument("--port", type=int, default=5007)
    p_lan.add_argument("--plan", type=Path, default=PLAN_ALL_PATH)
    p_lan.add_argument("--out-dir", type=Path, default=LAN_RAW_DIR)
    p_lan.add_argument("--batch", type=int, default=10)
    p_lan.add_argument("--modes", default="stream,ondemand")
    p_lan.add_argument("--limit-combos", type=int, default=None)
    p_lan.add_argument("--steps", type=int, default=None)
    p_lan.add_argument("--iface", default=None)
    p_lan.add_argument("--start-delay", type=float, default=1.0)

    p_ana = sub.add_parser("analyze", help="分析實測紀錄並產生 raw.csv 與 summary.md")
    p_ana.add_argument("--tables", type=Path, default=TABLES_NPZ_PATH)
    p_ana.add_argument("--docker-dir", type=Path, default=DOCKER_RAW_DIR)
    p_ana.add_argument("--lan-dir", type=Path, default=LAN_RAW_DIR)
    p_ana.add_argument("--out-dir", type=Path, default=RESULTS_DIR)

    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "plan":
        run_plan(
            root=args.root,
            formal_cache=args.formal_cache,
            geom_cache=args.geom_cache,
            params_path=args.params,
            out_dir=args.out_dir,
        )
    elif args.cmd == "docker":
        run_docker(
            plan_path=args.plan,
            out_dir=args.out_dir,
            quick=args.quick,
            start_delay=args.start_delay,
        )
    elif args.cmd == "lan":
        modes = [m.strip() for m in args.modes.split(",") if m.strip()]
        run_lan(
            host=args.host,
            port=args.port,
            plan_path=args.plan,
            out_dir=args.out_dir,
            batch=args.batch,
            modes=modes,
            limit_combos=args.limit_combos,
            steps=args.steps,
            iface=args.iface,
            start_delay=args.start_delay,
        )
    elif args.cmd == "analyze":
        run_analyze(
            tables_path=args.tables,
            docker_dir=args.docker_dir,
            lan_dir=args.lan_dir,
            out_dir=args.out_dir,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
