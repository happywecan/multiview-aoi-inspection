"""exp007 固定攝影機模擬伺服器（單檔、僅使用 Python 標準函式庫，支援 Python 3.8+）。

功能與協定：
- 監聽 TCP 連線（預設 0.0.0.0:5007），每條連線以獨立執行緒處理並啟用 TCP_NODELAY。
- 不讀寫任何檔案、不執行任何外部指令；啟動時僅印出監聽埠，不印出資料內容。
- 連線建立後，客戶端先送 4 bytes big-endian 長度 + JSON 標頭：
    {"mode": "sync" | "stream" | "ondemand", "sizes": [...], "dt": 0.5}
- 輸入上限驗證：標頭 <= 64 KB、步數 <= 2000、單張 <= 2 MB、開始時間 <= 60 秒後；
  若不合法則立即關閉連線。
- sync：每次收 8 bytes 任意資料，立即回傳 8 bytes double 的伺服器時鐘（time.perf_counter()）。
- stream / ondemand：客戶端再送 8 bytes double 作為第 0 步擷取時間 t0（伺服器時鐘）。
  - stream：於 t0 + k * dt 依序傳送 12 bytes 標頭（uint32 k, uint32 len, uint32 0xFFFFFFFF）
    + sizes[k] 隨機位元組；sendall 自然阻塞且不跳過畫面，全部送完後等客戶端關閉。
  - ondemand：每次收 200 bytes 請求（前 4 bytes 為 uint32 req_id，其餘補零），
    以 k = clamp(floor((now - t0) / dt), 0, N - 1) 回傳該張（帶回 req_id）；
    收到 req_id == 0xFFFFFFFF 或斷線即結束。

用法：
  python3 camera_server.py [--host 0.0.0.0] [--port 5007]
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
from typing import Any, List, Optional, Tuple

MAX_HEADER_BYTES = 64 * 1024
MAX_STEPS = 2000
MAX_FRAME_BYTES = 2 * 1024 * 1024
MAX_START_DELAY_S = 60.0
ONDEMAND_REQ_BYTES = 200
STREAM_REQ_ID = 0xFFFFFFFF
SPIN_WINDOW_S = 0.002

# 預先產生一塊 2 MB 隨機位元組供所有連線重用（唯讀，避免每張畫面重新配置）
_RANDOM_POOL = os.urandom(MAX_FRAME_BYTES)


def _recv_exact(conn: socket.socket, n: int) -> Optional[bytes]:
    """持續從 socket 讀取直到收滿 n bytes；若連線已關閉則回傳 None。"""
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


def _sleep_until(target: float) -> None:
    """精準等待至指定 perf_counter 時間點（最後約 2 ms 採短輪詢）。"""
    while True:
        rem = target - time.perf_counter()
        if rem <= 0.0:
            return
        if rem > SPIN_WINDOW_S:
            time.sleep(rem - SPIN_WINDOW_S)
        else:
            while time.perf_counter() < target:
                pass
            return


def _parse_and_validate_header(raw: bytes) -> Optional[Tuple[str, List[int], float]]:
    """解析並驗證 JSON 標頭欄位與上限；不合法時回傳 None。"""
    try:
        header = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None

    if not isinstance(header, dict):
        return None

    mode = header.get("mode")
    if mode not in ("sync", "stream", "ondemand"):
        return None

    dt = header.get("dt", 0.5)
    if isinstance(dt, bool) or not isinstance(dt, (int, float)) or not math.isfinite(float(dt)) or float(dt) <= 0.0:
        return None
    dt_f = float(dt)

    raw_sizes = header.get("sizes", [] if mode == "sync" else None)
    if not isinstance(raw_sizes, list):
        return None
    if len(raw_sizes) > MAX_STEPS:
        return None
    if mode in ("stream", "ondemand") and len(raw_sizes) == 0:
        return None

    sizes: List[int] = []
    for item in raw_sizes:
        if isinstance(item, bool) or not isinstance(item, int):
            return None
        if item < 0 or item > MAX_FRAME_BYTES:
            return None
        sizes.append(item)

    return mode, sizes, dt_f


def _handle_sync(conn: socket.socket) -> None:
    """處理時鐘對齊連線：每收 8 bytes 即回傳伺服器的 time.perf_counter()。"""
    while True:
        req = _recv_exact(conn, 8)
        if req is None:
            return
        now = time.perf_counter()
        conn.sendall(struct.pack("!d", now))


def _build_frame_buffer(sizes: List[int]) -> bytearray:
    """配置單一連線重用的傳送緩衝區（前 12 bytes 為標頭，後方為隨機酬載）。"""
    max_sz = max(sizes) if sizes else 0
    buf = bytearray(12 + max_sz)
    if max_sz > 0:
        buf[12:] = _RANDOM_POOL[:max_sz]
    return buf


def _handle_stream(conn: socket.socket, sizes: List[int], dt: float, t0: float) -> None:
    """處理串流模式：依序在 t0 + k * dt 送出所有畫面，不丟畫面。"""
    buf = _build_frame_buffer(sizes)
    mv = memoryview(buf)
    for k, sz in enumerate(sizes):
        _sleep_until(t0 + k * dt)
        struct.pack_into("!III", buf, 0, k, sz, STREAM_REQ_ID)
        conn.sendall(mv[: 12 + sz])

    # 全部送完後等待客戶端讀取完畢並關閉連線，避免提前 RST 截斷尾端資料
    while True:
        tail = conn.recv(1024)
        if not tail:
            break


def _handle_ondemand(conn: socket.socket, sizes: List[int], dt: float, t0: float) -> None:
    """處理隨需模式：收到 200 bytes 請求後回傳當下最新擷取的畫面。"""
    buf = _build_frame_buffer(sizes)
    mv = memoryview(buf)
    num_steps = len(sizes)

    while True:
        req = _recv_exact(conn, ONDEMAND_REQ_BYTES)
        if req is None:
            return
        (req_id,) = struct.unpack("!I", req[:4])
        if req_id == STREAM_REQ_ID:
            return

        now = time.perf_counter()
        k = int(math.floor((now - t0) / dt))
        if k < 0:
            k = 0
        elif k >= num_steps:
            k = num_steps - 1

        sz = sizes[k]
        struct.pack_into("!III", buf, 0, k, sz, req_id)
        conn.sendall(mv[: 12 + sz])


def _handle_client(conn: socket.socket) -> None:
    """單一 TCP 連線處理函式（於獨立執行緒執行）。"""
    try:
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

        len_raw = _recv_exact(conn, 4)
        if len_raw is None:
            return
        (hdr_len,) = struct.unpack("!I", len_raw)
        if hdr_len == 0 or hdr_len > MAX_HEADER_BYTES:
            return

        hdr_raw = _recv_exact(conn, hdr_len)
        if hdr_raw is None:
            return
        parsed = _parse_and_validate_header(hdr_raw)
        if parsed is None:
            return

        mode, sizes, dt = parsed
        if mode == "sync":
            _handle_sync(conn)
            return

        t0_raw = _recv_exact(conn, 8)
        if t0_raw is None:
            return
        (t0,) = struct.unpack("!d", t0_raw)
        if not math.isfinite(t0) or (t0 - time.perf_counter()) > MAX_START_DELAY_S:
            return

        if mode == "stream":
            _handle_stream(conn, sizes, dt, t0)
        else:
            _handle_ondemand(conn, sizes, dt, t0)
    except OSError:
        # 客戶端逾時關閉或斷線屬正常情境，直接結束此執行緒
        return
    finally:
        try:
            conn.close()
        except OSError:
            pass


def serve(host: str, port: int) -> None:
    """啟動多執行緒 TCP 伺服器並持續接受連線。"""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((host, port))
    srv.listen(128)
    actual_port = srv.getsockname()[1]
    # 啟動時只印出監聽埠，不印資料內容
    print(f"Listening on port {actual_port}", flush=True)

    try:
        while True:
            conn, _ = srv.accept()
            t = threading.Thread(target=_handle_client, args=(conn,), daemon=True)
            t.start()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            srv.close()
        except OSError:
            pass


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="exp007 固定攝影機 TCP 模擬伺服器")
    ap.add_argument("--host", default="0.0.0.0", help="監聽主機位址（預設 0.0.0.0）")
    ap.add_argument("--port", type=int, default=5007, help="監聽埠號（預設 5007）")
    args = ap.parse_args(argv)
    serve(args.host, args.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
