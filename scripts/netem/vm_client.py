"""exp004 Homelab 移動巡檢端（Requester / Client，跑在 VM1）

透過 TCP socket 向 VM2 送出 200 bytes 請求，並量測收到完整 50,000 bytes 回傳畫面的
端到端等待時間（使用本機 time.perf_counter，避免兩台 VM 時鐘偏移誤差），
將每筆量測寫入 CSV 供 src/exp004.py 與 Link 模型預測比較。

用法：
  python3 scripts/netem/vm_client.py --host <VM2_IP> --bw-mbps 2 --delay-ms 20 --loss 0.0
  python3 scripts/netem/vm_client.py --host <VM2_IP> --bw-mbps 2 --delay-ms 20 --loss 0.05 --append
"""
from __future__ import annotations

import argparse
import csv
import os
import socket
import struct
import time

REQ_BYTES = 200
FRAME_BYTES = 50_000


def recv_exact(conn: socket.socket, n: int) -> bytes | None:
    """持續讀取直到收滿 n bytes，若連線關閉則回傳 None。"""
    chunks = []
    received = 0
    while received < n:
        data = conn.recv(n - received)
        if not data:
            return None
        chunks.append(data)
        received += len(data)
    return b"".join(chunks)


def main():
    ap = argparse.ArgumentParser(description="exp004 VM1 移動端網路量測腳本")
    ap.add_argument("--host", required=True, help="VM2 伺服器 IP")
    ap.add_argument("--port", type=int, default=5005, help="VM2 伺服器埠號")
    ap.add_argument("--bw-mbps", type=float, required=True, help="目前 tc 設定頻寬 (Mbps)")
    ap.add_argument("--delay-ms", type=float, required=True, help="目前 tc 設定單向延遲 (ms)")
    ap.add_argument("--loss", type=float, default=0.0, help="目前 tc 設定封包遺失率 (0~1，例如 0.05)")
    ap.add_argument("--count", type=int, default=30, help="傳送次數")
    ap.add_argument("--warmup", type=int, default=3, help="暖機次數（不計入統計，跳過 TCP 慢啟動初期）")
    ap.add_argument("--interval-ms", type=float, default=1000.0, help="兩次請求間隔 (ms)")
    ap.add_argument("--timeout-ms", type=float, default=5000.0, help="單次請求超時上限 (ms)")
    ap.add_argument("--out", default="results/exp004/netem_raw.csv", help="輸出 CSV 路徑")
    ap.add_argument("--append", action="store_true", help="附加寫入既有 CSV（多組參數連續量測時使用）")
    a = ap.parse_args()

    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
    write_header = not (a.append and os.path.exists(a.out))

    def connect_sock() -> socket.socket:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        s.settimeout(a.timeout_ms / 1000.0)
        s.connect((a.host, a.port))
        return s

    sock = connect_sock()

    req_buf = bytearray(REQ_BYTES)
    rows = []
    total_iters = a.warmup + a.count

    try:
        for idx in range(total_iters):
            t0 = time.perf_counter()
            struct.pack_into("!Qd", req_buf, 0, idx, t0)
            timed_out = 0
            rtt_ms = float("nan")

            try:
                sock.sendall(req_buf)
                frame = recv_exact(sock, FRAME_BYTES)
                t1 = time.perf_counter()
                if frame is None:
                    raise ConnectionError("伺服器關閉連線")
                resp_seq = struct.unpack("!Q", frame[:8])[0]
                if resp_seq != idx:
                    raise ValueError(f"序號不符: 預期 {idx}, 收到 {resp_seq}")
                rtt_ms = (t1 - t0) * 1000.0
            except (socket.timeout, TimeoutError, ConnectionError):
                timed_out = 1
                rtt_ms = a.timeout_ms
                # 超時或斷線後重建 TCP 連線，避免殘留位元組導致後續序號錯位
                sock.close()
                sock = connect_sock()

            if idx >= a.warmup:
                rows.append(
                    {
                        "seq": idx - a.warmup,
                        "bandwidth_mbps": a.bw_mbps,
                        "delay_ms": a.delay_ms,
                        "loss": a.loss,
                        "interval_ms": a.interval_ms,
                        "measured_rtt_ms": f"{rtt_ms:.3f}",
                        "timed_out": timed_out,
                    }
                )

            if idx < total_iters - 1:
                elapsed_s = time.perf_counter() - t0
                sleep_s = (a.interval_ms / 1000.0) - elapsed_s
                if sleep_s > 0:
                    time.sleep(sleep_s)
    finally:
        sock.close()

    fieldnames = [
        "seq",
        "bandwidth_mbps",
        "delay_ms",
        "loss",
        "interval_ms",
        "measured_rtt_ms",
        "timed_out",
    ]
    mode = "a" if not write_header else "w"
    with open(a.out, mode, newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        if write_header:
            w.writeheader()
        w.writerows(rows)

    valid = [float(r["measured_rtt_ms"]) for r in rows if r["timed_out"] == 0]
    mean_str = f"{sum(valid)/len(valid):.1f} ms" if valid else "N/A"
    print(
        f"[完成] bw={a.bw_mbps}Mbps, delay={a.delay_ms}ms, loss={a.loss}, "
        f"有效樣本={len(valid)}/{len(rows)}, 實測平均={mean_str} -> {a.out}"
    )


if __name__ == "__main__":
    main()
