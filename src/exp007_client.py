"""exp007 移動巡檢端即時 TCP 客戶端（僅使用 Python 標準函式庫，可在 python:3.12-slim 執行）。

功能：
1. 時鐘對齊（sync_clock）：對 camera_server 執行 20 次往返量測，取 RTT 最小者估計
   offset = server_time - (t_send + t_recv) / 2。
2. run_stream：背景接收執行緒記錄每張完整抵達時間（相對第 0 步擷取時間）與實際收到的
   應用層位元組數，步結束後最多再等 5 秒即關閉。
3. run_ondemand：依 exp006 的觸發規則（低信心門檻、連續次數、held 沿用、冷卻與超時）
   即時送出 200 bytes 請求並等待回應，記錄每步動作、cap_k、時間與上下行位元組。
4. CLI：支援依 plan.json 分批多執行緒同時連線，並於 Linux 選用 --iface 記錄網卡
   `/sys/class/net/<iface>/statistics/{rx,tx}_bytes` 差值。

注意：本模組嚴禁匯入 numpy 或第三方套件，且輸出 JSON 不得寫入伺服器主機名稱或 IP。
"""
from __future__ import annotations

import argparse
import json
import math
import os
import socket
import struct
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

DT_DEFAULT = 0.5
PROC_TIME_DEFAULT = 0.03
TIMEOUT_DEFAULT = 0.5
REUSE_MAX_DEFAULT = 0.5
COOLDOWN_STEPS_DEFAULT = 2
LOW_CONF_STREAK_DEFAULT = 2
REQ_BYTES_DEFAULT = 200
SYNC_ROUNDS_DEFAULT = 20
POST_WAIT_DEFAULT = 5.0
START_DELAY_DEFAULT = 1.0
SPIN_WINDOW_S = 0.002
LATE_THRESHOLD_S = 0.020
STOP_REQ_ID = 0xFFFFFFFF


def _sleep_until(target: float, spin_s: float = SPIN_WINDOW_S) -> None:
    """精準等待至指定 perf_counter 時間點（最後約 2 ms 採短輪詢）。"""
    while True:
        rem = target - time.perf_counter()
        if rem <= 0.0:
            return
        if rem > spin_s:
            time.sleep(rem - spin_s)
        else:
            while time.perf_counter() < target:
                pass
            return


def _recv_exact(conn: socket.socket, n: int) -> Optional[bytes]:
    """阻塞讀取直到收滿 n bytes；連線關閉時回傳 None。"""
    if n == 0:
        return b""
    chunks: List[bytes] = []
    received = 0
    while received < n:
        chunk = conn.recv(n - received)
        if not chunk:
            return None
        chunks.append(chunk)
        received += len(chunk)
    return b"".join(chunks)


def _send_init_header(
    sock: socket.socket,
    mode: str,
    sizes: List[int],
    dt: float,
    t0_server: Optional[float] = None,
) -> None:
    """傳送 4 bytes 長度前綴 + JSON 標頭，若非 sync 則補送 8 bytes t0（伺服器時鐘）。"""
    hdr_bytes = json.dumps(
        {"mode": mode, "sizes": sizes, "dt": dt},
        separators=(",", ":"),
    ).encode("utf-8")
    payload = struct.pack("!I", len(hdr_bytes)) + hdr_bytes
    if t0_server is not None:
        payload += struct.pack("!d", t0_server)
    sock.sendall(payload)


def _connect_nodelay(host: str, port: int, timeout_s: Optional[float] = None) -> socket.socket:
    """建立已設定 TCP_NODELAY 的 TCP 連線。"""
    sock = socket.create_connection((host, port), timeout=timeout_s)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    return sock


def sync_clock(
    host: str,
    port: int,
    rounds: int = SYNC_ROUNDS_DEFAULT,
    timeout_s: float = 10.0,
) -> Tuple[float, float]:
    """進行多次時鐘對齊量測，取 RTT 最小者回傳 `(offset_s, min_rtt_s)`。

    換算關係：server_time ≈ client_time + offset_s。
    """
    if rounds <= 0:
        raise ValueError(f"rounds 必須大於 0：{rounds}")

    sock = _connect_nodelay(host, port, timeout_s=timeout_s)
    probe = b"\x00" * 8
    best_rtt = float("inf")
    best_offset = 0.0

    try:
        _send_init_header(sock, "sync", [], DT_DEFAULT)
        for _ in range(rounds):
            t_send = time.perf_counter()
            sock.sendall(probe)
            raw = _recv_exact(sock, 8)
            t_recv = time.perf_counter()
            if raw is None:
                raise ConnectionError("時鐘對齊期間伺服器提前關閉連線")
            (server_time,) = struct.unpack("!d", raw)
            rtt = t_recv - t_send
            if rtt < best_rtt:
                best_rtt = rtt
                best_offset = server_time - 0.5 * (t_send + t_recv)
    finally:
        try:
            sock.close()
        except OSError:
            pass

    return best_offset, best_rtt


def _close_socket_quietly(sock: socket.socket) -> None:
    """安全關閉 socket（先嘗試 shutdown 以喚醒阻塞中的 recv）。"""
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


def run_stream(
    host: str,
    port: int,
    sizes: List[int],
    dt: float = DT_DEFAULT,
    start_delay: float = START_DELAY_DEFAULT,
    post_wait_s: float = POST_WAIT_DEFAULT,
    sync_rounds: int = SYNC_ROUNDS_DEFAULT,
    clock_offset: Optional[float] = None,
    sync_barrier: Optional[threading.Barrier] = None,
) -> Dict[str, Any]:
    """執行 stream 模式量測，回傳每張相對抵達時間（未收到為 nan）與應用層位元組統計。"""
    num_steps = len(sizes)
    expected_bytes = sum(int(s) for s in sizes)
    arrival_times: List[float] = [float("nan")] * num_steps

    min_rtt = float("nan")
    if clock_offset is None:
        clock_offset, min_rtt = sync_clock(host, port, rounds=sync_rounds)

    if sync_barrier is not None:
        try:
            sync_barrier.wait(timeout=30.0)
        except threading.BrokenBarrierError:
            pass

    t0_client = time.perf_counter() + start_delay
    t0_server = t0_client + clock_offset

    sock = _connect_nodelay(host, port, timeout_s=15.0)
    sock.settimeout(0.1)

    stop_event = threading.Event()
    all_done_event = threading.Event()
    stats_lock = threading.Lock()
    rx_state = {
        "payload_bytes": 0,
        "wire_app_bytes": 0,
        "frames_done": 0,
        "error": None,
    }

    def _rx_worker() -> None:
        """背景接收執行緒：逐張讀取 12 bytes 標頭與酬載並記錄收完時間。"""
        hdr_buf = bytearray()
        state = "header"
        cur_k = 0
        cur_len = 0
        rem_payload = 0

        try:
            while not stop_event.is_set():
                if state == "header":
                    need = 12 - len(hdr_buf)
                    try:
                        chunk = sock.recv(need)
                    except socket.timeout:
                        continue
                    if not chunk:
                        break
                    hdr_buf.extend(chunk)
                    with stats_lock:
                        rx_state["wire_app_bytes"] += len(chunk)
                    if len(hdr_buf) == 12:
                        cur_k, cur_len, _ = struct.unpack("!III", hdr_buf)
                        hdr_buf.clear()
                        if cur_len == 0:
                            arr_rel = time.perf_counter() - t0_client
                            if 0 <= cur_k < num_steps:
                                arrival_times[cur_k] = arr_rel
                            with stats_lock:
                                rx_state["frames_done"] += 1
                                if rx_state["frames_done"] >= num_steps:
                                    all_done_event.set()
                                    break
                        else:
                            state = "payload"
                            rem_payload = cur_len
                else:
                    try:
                        chunk = sock.recv(min(65536, rem_payload))
                    except socket.timeout:
                        continue
                    if not chunk:
                        break
                    n = len(chunk)
                    rem_payload -= n
                    with stats_lock:
                        rx_state["payload_bytes"] += n
                        rx_state["wire_app_bytes"] += n
                    if rem_payload == 0:
                        arr_rel = time.perf_counter() - t0_client
                        if 0 <= cur_k < num_steps:
                            arrival_times[cur_k] = arr_rel
                        with stats_lock:
                            rx_state["frames_done"] += 1
                            if rx_state["frames_done"] >= num_steps:
                                all_done_event.set()
                                break
                        state = "header"
        except OSError as exc:
            if not stop_event.is_set():
                with stats_lock:
                    rx_state["error"] = str(exc)

    rx_thread = threading.Thread(target=_rx_worker, daemon=True)
    try:
        _send_init_header(sock, "stream", sizes, dt, t0_server=t0_server)
        rx_thread.start()

        deadline = t0_client + num_steps * dt + post_wait_s
        while not all_done_event.is_set():
            rem = deadline - time.perf_counter()
            if rem <= 0.0:
                break
            all_done_event.wait(timeout=min(rem, 0.25))
    finally:
        stop_event.set()
        _close_socket_quietly(sock)
        rx_thread.join(timeout=2.0)

    with stats_lock:
        rx_bytes = int(rx_state["payload_bytes"])
        rx_wire_app_bytes = int(rx_state["wire_app_bytes"])

    return {
        "arrival_times": arrival_times,
        "rx_bytes": rx_bytes,
        "rx_wire_app_bytes": rx_wire_app_bytes,
        "expected_bytes": expected_bytes,
        "clock_offset_s": clock_offset,
        "min_rtt_s": min_rtt,
    }


def run_ondemand(
    host: str,
    port: int,
    sizes: List[int],
    local_conf: List[float],
    theta: float,
    dt: float = DT_DEFAULT,
    start_delay: float = START_DELAY_DEFAULT,
    proc_time: float = PROC_TIME_DEFAULT,
    timeout: float = TIMEOUT_DEFAULT,
    reuse_max: float = REUSE_MAX_DEFAULT,
    cooldown_steps: int = COOLDOWN_STEPS_DEFAULT,
    low_conf_streak: int = LOW_CONF_STREAK_DEFAULT,
    req_bytes: int = REQ_BYTES_DEFAULT,
    sync_rounds: int = SYNC_ROUNDS_DEFAULT,
    clock_offset: Optional[float] = None,
    sync_barrier: Optional[threading.Barrier] = None,
) -> Dict[str, Any]:
    """即時執行 exp006 的 ondemand 規則，回傳每步紀錄與通訊統計。"""
    num_steps = len(sizes)
    if len(local_conf) != num_steps:
        raise ValueError(f"sizes 長度 {num_steps} 與 local_conf 長度 {len(local_conf)} 不一致")

    min_rtt = float("nan")
    if clock_offset is None:
        clock_offset, min_rtt = sync_clock(host, port, rounds=sync_rounds)

    if sync_barrier is not None:
        try:
            sync_barrier.wait(timeout=30.0)
        except threading.BrokenBarrierError:
            pass

    t0_client = time.perf_counter() + start_delay
    t0_server = t0_client + clock_offset

    sock = _connect_nodelay(host, port, timeout_s=15.0)
    sock.settimeout(0.1)

    stop_event = threading.Event()
    cond = threading.Condition()
    received_frames: List[Tuple[int, int, float]] = []  # (req_id, cap_k, arr_rel)
    arrived_by_req: Dict[int, Tuple[int, float]] = {}
    rx_state = {
        "payload_bytes": 0,
        "wire_app_bytes": 0,
        "error": None,
    }

    def _rx_worker() -> None:
        """背景接收執行緒：讀取 ondemand 回傳畫面並通知等待中的主執行緒。"""
        hdr_buf = bytearray()
        state = "header"
        cur_k = 0
        cur_len = 0
        cur_req_id = 0
        rem_payload = 0

        try:
            while not stop_event.is_set():
                if state == "header":
                    need = 12 - len(hdr_buf)
                    try:
                        chunk = sock.recv(need)
                    except socket.timeout:
                        continue
                    if not chunk:
                        break
                    hdr_buf.extend(chunk)
                    with cond:
                        rx_state["wire_app_bytes"] += len(chunk)
                    if len(hdr_buf) == 12:
                        cur_k, cur_len, cur_req_id = struct.unpack("!III", hdr_buf)
                        hdr_buf.clear()
                        if cur_len == 0:
                            arr_rel = time.perf_counter() - t0_client
                            with cond:
                                received_frames.append((cur_req_id, cur_k, arr_rel))
                                arrived_by_req[cur_req_id] = (cur_k, arr_rel)
                                cond.notify_all()
                        else:
                            state = "payload"
                            rem_payload = cur_len
                else:
                    try:
                        chunk = sock.recv(min(65536, rem_payload))
                    except socket.timeout:
                        continue
                    if not chunk:
                        break
                    n = len(chunk)
                    rem_payload -= n
                    with cond:
                        rx_state["payload_bytes"] += n
                        rx_state["wire_app_bytes"] += n
                    if rem_payload == 0:
                        arr_rel = time.perf_counter() - t0_client
                        with cond:
                            received_frames.append((cur_req_id, cur_k, arr_rel))
                            arrived_by_req[cur_req_id] = (cur_k, arr_rel)
                            cond.notify_all()
                        state = "header"
        except OSError as exc:
            if not stop_event.is_set():
                with cond:
                    rx_state["error"] = str(exc)
                    cond.notify_all()
        finally:
            with cond:
                cond.notify_all()

    rx_thread = threading.Thread(target=_rx_worker, daemon=True)
    steps_records: List[Dict[str, Any]] = []
    requests = 0
    timeouts = 0
    late_steps = 0
    streak = 0
    last_req_step = -10**9
    next_req_id = 0
    req_buf = bytearray(req_bytes)

    try:
        _send_init_header(sock, "ondemand", sizes, dt, t0_server=t0_server)
        rx_thread.start()

        for t in range(num_steps):
            step_start = t0_client + t * dt
            decision_target = step_start + proc_time
            _sleep_until(decision_target)
            t_decide = time.perf_counter()
            t_decide_rel = t_decide - t0_client
            step_late = (t_decide - decision_target) > LATE_THRESHOLD_S

            # 取得截至此刻已完整收到的最新遠端畫面
            with cond:
                held_frame = received_frames[-1] if received_frames else None

            lc = float(local_conf[t])
            req_time: Optional[float] = None
            arr_time: Optional[float] = None
            cap_k: Optional[int] = None

            if lc >= theta:
                streak = 0
                action = "local"
                comp_time = t_decide_rel
            else:
                streak += 1
                held_cap_k = held_frame[1] if held_frame is not None else -1
                if held_frame is not None and (t * dt - held_cap_k * dt) <= (reuse_max + 1e-12):
                    action = "reuse"
                    cap_k = held_cap_k
                    comp_time = t_decide_rel
                elif streak >= low_conf_streak and (t - last_req_step) >= cooldown_steps:
                    last_req_step = t
                    req_id = next_req_id
                    next_req_id += 1
                    requests += 1

                    struct.pack_into("!I", req_buf, 0, req_id)
                    req_time = time.perf_counter() - t0_client
                    sock.sendall(req_buf)

                    deadline = step_start + timeout
                    with cond:
                        while req_id not in arrived_by_req and rx_state["error"] is None and not stop_event.is_set():
                            rem = deadline - time.perf_counter()
                            if rem <= 0.0:
                                break
                            cond.wait(timeout=rem)
                        matched = arrived_by_req.get(req_id)

                    if matched is not None and matched[1] <= (t * dt + timeout):
                        cap_k, arr_time = matched
                        action = "request_ok"
                        comp_time = arr_time + proc_time
                    else:
                        timeouts += 1
                        action = "request_timeout"
                        comp_time = time.perf_counter() - t0_client
                else:
                    action = "none"
                    comp_time = t_decide_rel

            if (time.perf_counter() - (step_start + dt)) > LATE_THRESHOLD_S:
                step_late = True
            if step_late:
                late_steps += 1

            steps_records.append(
                {
                    "step": t,
                    "action": action,
                    "cap_k": cap_k,
                    "completion_time": comp_time,
                    "request_time": req_time,
                    "arrival_time": arr_time,
                }
            )

        # 通知伺服器結束 ondemand 連線
        try:
            struct.pack_into("!I", req_buf, 0, STOP_REQ_ID)
            sock.sendall(req_buf)
        except OSError:
            pass
    finally:
        stop_event.set()
        _close_socket_quietly(sock)
        rx_thread.join(timeout=2.0)

    with cond:
        rx_bytes = int(rx_state["payload_bytes"])
        rx_wire_app_bytes = int(rx_state["wire_app_bytes"])

    return {
        "steps": steps_records,
        "requests": requests,
        "timeouts": timeouts,
        "tx_bytes": requests * req_bytes,
        "rx_bytes": rx_bytes,
        "rx_wire_app_bytes": rx_wire_app_bytes,
        "late_steps": late_steps,
        "clock_offset_s": clock_offset,
        "min_rtt_s": min_rtt,
    }


def _read_linux_iface_bytes(iface: Optional[str]) -> Optional[Tuple[int, int]]:
    """於 Linux 讀取指定網卡的 (rx_bytes, tx_bytes)，不適用或失敗時回傳 None。"""
    if not iface or not sys.platform.startswith("linux"):
        return None
    rx_path = f"/sys/class/net/{iface}/statistics/rx_bytes"
    tx_path = f"/sys/class/net/{iface}/statistics/tx_bytes"
    try:
        with open(rx_path, "r", encoding="utf-8") as frx, open(tx_path, "r", encoding="utf-8") as ftx:
            return int(frx.read().strip()), int(ftx.read().strip())
    except OSError:
        return None


def _sanitize_json(obj: Any) -> Any:
    """遞迴將 NaN/Inf 轉為 None，確保輸出符合標準 JSON 格式。"""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_json(v) for v in obj]
    return obj


def execute_plan(
    host: str,
    port: int,
    plan: Dict[str, Any],
    modes: List[str],
    batch: int = 10,
    iface: Optional[str] = None,
    start_delay: float = START_DELAY_DEFAULT,
) -> Dict[str, Any]:
    """依 plan 字典與指定模式執行分批並發測試，回傳完整結果結構（不含 IP/主機名稱）。"""
    dt = float(plan.get("dt", DT_DEFAULT))
    theta = float(plan["theta"])
    combos: List[Dict[str, Any]] = plan["combos"]

    results: List[Dict[str, Any]] = []
    iface_stats: Dict[str, Dict[str, int]] = {}

    for mode in modes:
        if mode not in ("stream", "ondemand"):
            raise ValueError(f"不支援的模式：{mode}")

        net_before = _read_linux_iface_bytes(iface)
        mode_records: List[Optional[Dict[str, Any]]] = [None] * len(combos)

        for batch_start in range(0, len(combos), max(1, batch)):
            batch_end = min(len(combos), batch_start + max(1, batch))
            batch_size = batch_end - batch_start
            barrier = threading.Barrier(batch_size) if batch_size > 1 else None
            errors: List[Tuple[int, BaseException]] = []
            err_lock = threading.Lock()

            def _worker(global_idx: int, combo: Dict[str, Any]) -> None:
                try:
                    cid = int(combo["id"])
                    sizes = [int(x) for x in combo["sizes"]]
                    if mode == "stream":
                        res = run_stream(
                            host=host,
                            port=port,
                            sizes=sizes,
                            dt=dt,
                            start_delay=start_delay,
                            sync_barrier=barrier,
                        )
                    else:
                        local_conf = [float(x) for x in combo["local_conf"]]
                        res = run_ondemand(
                            host=host,
                            port=port,
                            sizes=sizes,
                            local_conf=local_conf,
                            theta=theta,
                            dt=dt,
                            start_delay=start_delay,
                            sync_barrier=barrier,
                        )
                    mode_records[global_idx] = {"mode": mode, "id": cid, **res}
                except BaseException as exc:
                    with err_lock:
                        errors.append((global_idx, exc))
                    if barrier is not None:
                        try:
                            barrier.abort()
                        except Exception:
                            pass

            threads = [
                threading.Thread(target=_worker, args=(idx, combos[idx]), daemon=True)
                for idx in range(batch_start, batch_end)
            ]
            for th in threads:
                th.start()
            for th in threads:
                th.join()

            if errors:
                idx0, exc0 = errors[0]
                raise RuntimeError(f"模式 {mode} 組合索引 {idx0} 執行失敗：{exc0}") from exc0

        net_after = _read_linux_iface_bytes(iface)
        if net_before is not None and net_after is not None:
            rx_diff = net_after[0] - net_before[0]
            tx_diff = net_after[1] - net_before[1]
            iface_stats[mode] = {
                "rx_bytes": rx_diff,
                "tx_bytes": tx_diff,
                "total_bytes": rx_diff + tx_diff,
            }

        for rec in mode_records:
            if rec is not None:
                results.append(rec)

    payload: Dict[str, Any] = {
        "dt": dt,
        "theta": theta,
        "modes": modes,
        "batch": batch,
        "results": results,
    }
    if iface:
        payload["iface"] = iface
    if iface_stats:
        payload["iface_stats"] = iface_stats
    return _sanitize_json(payload)


def build_parser() -> argparse.ArgumentParser:
    """建立命令列參數解析器。"""
    ap = argparse.ArgumentParser(description="exp007 即時網路封包重播客戶端")
    ap.add_argument("--host", required=True, help="camera_server 主機位址")
    ap.add_argument("--port", type=int, default=5007, help="camera_server 埠號（預設 5007）")
    ap.add_argument("--plan", required=True, help="輸入 plan.json 路徑")
    ap.add_argument("--out", required=True, help="輸出 JSON 路徑")
    ap.add_argument("--batch", type=int, default=10, help="同批並發連線數（預設 10）")
    ap.add_argument("--modes", default="stream,ondemand", help="執行模式，逗號分隔（預設 stream,ondemand）")
    ap.add_argument("--iface", default=None, help="Linux 網卡名稱（選填，用於統計 /sys/class/net 流量）")
    ap.add_argument("--start-delay", type=float, default=START_DELAY_DEFAULT, help="對齊後延遲開始秒數（預設 1.0）")
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    with open(args.plan, "r", encoding="utf-8") as f:
        plan = json.load(f)

    modes = [m.strip() for m in args.modes.split(",") if m.strip()]
    out_data = execute_plan(
        host=args.host,
        port=args.port,
        plan=plan,
        modes=modes,
        batch=args.batch,
        iface=args.iface,
        start_delay=args.start_delay,
    )

    out_dir = os.path.dirname(args.out)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(out_data, f, ensure_ascii=False, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
