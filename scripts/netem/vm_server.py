"""exp004 Homelab 固定攝影機端（Responder / Server，跑在 VM2）

監聽 TCP 連線，收到移動端傳來的 200 bytes 請求封包後，
立即回傳 50,000 bytes 的模擬壓縮畫面封包（與 src/sim.py 常數一致）。

用法：
  python3 scripts/netem/vm_server.py --host 0.0.0.0 --port 5005
"""
from __future__ import annotations

import argparse
import socket
import struct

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


def handle_client(conn: socket.socket, addr: tuple[str, int]) -> None:
    """處理單一連線的請求與 50 KB 畫面回傳。"""
    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    payload = bytearray(FRAME_BYTES)
    print(f"[連線] 來自 {addr[0]}:{addr[1]}")
    try:
        while True:
            req = recv_exact(conn, REQ_BYTES)
            if req is None:
                break
            seq, _ = struct.unpack("!Qd", req[:16])
            struct.pack_into("!Q", payload, 0, seq)
            conn.sendall(payload)
    except OSError as exc:
        print(f"[警告] 連線 {addr[0]}:{addr[1]} 中斷: {exc}")
    finally:
        conn.close()
        print(f"[關閉] {addr[0]}:{addr[1]}")


def main():
    ap = argparse.ArgumentParser(description="exp004 VM2 固定攝影機回傳伺服器")
    ap.add_argument("--host", default="0.0.0.0", help="綁定 IP 位址")
    ap.add_argument("--port", type=int, default=5005, help="監聽埠號")
    a = ap.parse_args()

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((a.host, a.port))
    srv.listen(8)
    print(f"[啟動] 監聽 {a.host}:{a.port}（REQ={REQ_BYTES}B, FRAME={FRAME_BYTES}B）")

    try:
        while True:
            conn, addr = srv.accept()
            handle_client(conn, addr)
    except KeyboardInterrupt:
        print("\n[停止] 伺服器已關閉")
    finally:
        srv.close()


if __name__ == "__main__":
    main()
