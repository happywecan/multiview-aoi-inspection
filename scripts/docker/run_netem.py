"""exp004 / exp005 本機 Docker tc netem 封包量測協調腳本（在主機執行）

透過 docker compose 啟動 client 與 server 兩個隔離容器，
使用 docker compose exec 在兩端雙向對稱套用 tc 設定腳本
（預設為舊版 setup_netem.sh，可用 --script v2 切換為校正版 setup_netem_v2.sh），
並由 client 執行 scripts/netem/vm_client.py 依序量測所有參數組合，
最後將結果寫入指定 CSV 路徑（預設：v1 -> results/exp004/netem_raw.csv，
v2 -> results/exp005/netem_raw.csv）。

注意：此為單機容器虛擬網路（veth + bridge + tc netem）模擬鏈路，不是實體網路。

用法：
  python scripts/docker/run_netem.py --quick
  python scripts/docker/run_netem.py
  python scripts/docker/run_netem.py --script v2 --quick
  python scripts/docker/run_netem.py --script v2
"""
from __future__ import annotations

import argparse
import itertools
import subprocess
import sys
import time
from pathlib import Path

DOCKER_DIR = Path(__file__).resolve().parent
REPO_ROOT = DOCKER_DIR.parent.parent
COMPOSE_FILE = DOCKER_DIR / "docker-compose.yml"
CONTAINER_OUT_CSV = "/tmp/netem_raw.csv"
NETEM_SCRIPTS = {
    "v1": "/app/scripts/netem/setup_netem.sh",
    "v2": "/app/scripts/netem/setup_netem_v2.sh",
}


def run_compose(
    args: list[str],
    *,
    capture: bool = False,
    text: bool = True,
    check: bool = True,
) -> subprocess.CompletedProcess:
    """執行 docker compose 子指令。"""
    cmd = ["docker", "compose", "-f", str(COMPOSE_FILE), *args]
    return subprocess.run(
        cmd,
        cwd=str(DOCKER_DIR),
        check=check,
        capture_output=capture,
        text=text,
    )


def exec_in_service(
    service: str,
    cmd: list[str],
    *,
    capture: bool = False,
    text: bool = True,
    check: bool = True,
) -> subprocess.CompletedProcess:
    """透過 docker compose exec -T 在指定容器內執行指令。"""
    return run_compose(
        ["exec", "-T", service, *cmd],
        capture=capture,
        text=text,
        check=check,
    )


def detect_iface(service: str) -> str:
    """偵測容器在 compose 網路上的非 loopback IPv4 網卡名稱（通常為 eth0）。"""
    res = exec_in_service(
        service,
        ["ip", "-o", "-4", "addr", "show", "scope", "global"],
        capture=True,
    )
    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            # 去除可能附帶的 @if... 後綴，例如 eth0@if12
            return parts[1].split("@", 1)[0]
    return "eth0"


def wait_for_server(timeout_s: float = 20.0) -> None:
    """等待 server 容器開始監聽 5005 埠。"""
    deadline = time.monotonic() + timeout_s
    probe_code = (
        "import socket; "
        "s = socket.create_connection(('server', 5005), timeout=1.0); "
        "s.close()"
    )
    while time.monotonic() < deadline:
        res = exec_in_service(
            "client",
            ["python3", "-c", probe_code],
            capture=True,
            check=False,
        )
        if res.returncode == 0:
            return
        time.sleep(0.3)
    raise TimeoutError(f"等待 server:5005 就緒逾時（>{timeout_s:.0f}s）")


def apply_symmetric_netem(
    client_iface: str,
    server_iface: str,
    bw_mbps: float,
    delay_ms: float,
    loss_frac: float,
    setup_script: str = NETEM_SCRIPTS["v1"],
) -> None:
    """在 client 與 server 兩端出向（egress）套用相同的 tc tbf + netem 規則。"""
    bw_str = f"{bw_mbps:g}"
    delay_str = f"{delay_ms:g}"
    loss_pct_str = f"{loss_frac * 100.0:g}"

    for svc, iface in (("client", client_iface), ("server", server_iface)):
        exec_in_service(
            svc,
            [
                "bash",
                setup_script,
                "apply",
                iface,
                bw_str,
                delay_str,
                loss_pct_str,
            ],
            capture=True,
        )


def clear_symmetric_netem(
    client_iface: str,
    server_iface: str,
    setup_script: str = NETEM_SCRIPTS["v1"],
) -> None:
    """清除 client 與 server 兩端的 tc qdisc 規則。"""
    for svc, iface in (("client", client_iface), ("server", server_iface)):
        exec_in_service(
            svc,
            ["bash", setup_script, "clear", iface],
            capture=True,
            check=False,
        )


def check_netem_env(
    client_iface: str,
    server_iface: str,
    setup_script: str,
) -> None:
    """執行 setup_netem_v2.sh 的前置環境檢核並印出結果。"""
    for svc, iface in (("client", client_iface), ("server", server_iface)):
        res = exec_in_service(
            svc,
            ["bash", setup_script, "check", iface],
            capture=True,
            check=False,
        )
        if res.stdout.strip():
            print(f"[前置檢核:{svc}]")
            print(res.stdout.strip())


def show_netem_stats(
    client_iface: str,
    server_iface: str,
    setup_script: str,
) -> None:
    """讀取並顯示兩端 tc -s qdisc 統計（含 dropped 與 overlimits）。"""
    for svc, iface in (("client", client_iface), ("server", server_iface)):
        res = exec_in_service(
            svc,
            ["bash", setup_script, "show", iface],
            capture=True,
            check=False,
        )
        if res.stdout.strip():
            print(f"[qdisc統計:{svc}] {res.stdout.strip()}")


def build_param_grid(quick: bool) -> list[tuple[float, float, float, float]]:
    """產生與 src/exp004.py 一致的網路參數掃描組合。"""
    bws = [2.0, 10.0] if quick else [2.0, 5.0, 10.0]
    delays = [20.0] if quick else [20.0, 100.0]
    losses = [0.0] if quick else [0.0, 0.05]
    intervals = [1000.0] if quick else [1000.0, 150.0]
    return list(itertools.product(bws, delays, losses, intervals))


def resolve_output_path(raw_out: str) -> Path:
    """將輸出路徑解析為絕對路徑（相對路徑以專案根目錄為基準）。"""
    p = Path(raw_out)
    return p if p.is_absolute() else (REPO_ROOT / p)


def main() -> int:
    ap = argparse.ArgumentParser(
        description="exp004 / exp005: 使用本機 Docker 容器 + tc netem 執行真實封包量測"
    )
    ap.add_argument(
        "--quick",
        action="store_true",
        help="僅執行少量參數組合（對齊 src/exp004.py --quick）以快速驗證流程",
    )
    ap.add_argument(
        "--script",
        choices=["v1", "v2"],
        default="v1",
        help="選擇 tc 設定腳本版本：v1=setup_netem.sh（預設），v2=setup_netem_v2.sh",
    )
    ap.add_argument(
        "--out",
        default=None,
        help="輸出 CSV 路徑（預設：v1 為 results/exp004/netem_raw.csv，v2 為 results/exp005/netem_raw.csv）",
    )
    ap.add_argument(
        "--count",
        type=int,
        default=None,
        help="每組有效量測次數（預設：--quick 為 10，完整為 30）",
    )
    ap.add_argument(
        "--warmup",
        type=int,
        default=3,
        help="每組暖機次數（不計入統計，預設 3）",
    )
    ap.add_argument(
        "--timeout-ms",
        type=float,
        default=5000.0,
        help="單次請求超時上限 (ms)，預設 5000",
    )
    ap.add_argument(
        "--no-build",
        action="store_true",
        help="跳過 docker compose build（僅在映像已存在時使用）",
    )
    a = ap.parse_args()

    setup_script = NETEM_SCRIPTS[a.script]
    raw_out = a.out or (
        "results/exp004/netem_raw.csv"
        if a.script == "v1"
        else "results/exp005/netem_raw.csv"
    )
    count = a.count if a.count is not None else (10 if a.quick else 30)
    combos = build_param_grid(a.quick)
    out_path = resolve_output_path(raw_out)

    print(
        f"[啟動] Docker tc netem 量測（腳本={a.script}, {'quick' if a.quick else '完整'}模式，"
        f"共 {len(combos)} 組、每組 {count} 筆 + 暖機 {a.warmup} 筆）"
    )

    up_args = ["up", "-d"] if a.no_build else ["up", "-d", "--build"]
    run_compose(up_args)

    client_iface = "eth0"
    server_iface = "eth0"
    try:
        wait_for_server()
        client_iface = detect_iface("client")
        server_iface = detect_iface("server")
        print(f"[就緒] server:5005 已啟動；網卡 client={client_iface}, server={server_iface}")

        if a.script == "v2":
            check_netem_env(client_iface, server_iface, setup_script)

        # 清除容器內可能殘留的舊暫存檔
        exec_in_service("client", ["rm", "-f", CONTAINER_OUT_CSV])

        for idx, (bw, delay, loss, interval) in enumerate(combos, start=1):
            print(
                f"[{idx}/{len(combos)}] 套用雙向 netem ({a.script}): "
                f"bw={bw:g}Mbps, delay={delay:g}ms, loss={loss * 100:g}%, interval={interval:g}ms"
            )
            apply_symmetric_netem(
                client_iface, server_iface, bw, delay, loss, setup_script=setup_script
            )

            client_cmd = [
                "python3",
                "/app/scripts/netem/vm_client.py",
                "--host",
                "server",
                "--port",
                "5005",
                "--bw-mbps",
                str(bw),
                "--delay-ms",
                str(delay),
                "--loss",
                str(loss),
                "--interval-ms",
                str(interval),
                "--count",
                str(count),
                "--warmup",
                str(a.warmup),
                "--timeout-ms",
                str(a.timeout_ms),
                "--out",
                CONTAINER_OUT_CSV,
            ]
            if idx > 1:
                client_cmd.append("--append")

            exec_in_service("client", client_cmd)
            if a.script == "v2":
                show_netem_stats(client_iface, server_iface, setup_script)

        clear_symmetric_netem(client_iface, server_iface, setup_script=setup_script)

        # 從容器取出 CSV 並寫入主機指定路徑（避免掛載主機路徑產生權限差異）
        csv_res = exec_in_service(
            "client",
            ["cat", CONTAINER_OUT_CSV],
            capture=True,
            text=False,
        )
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(csv_res.stdout)
        print(f"[完成] 已輸出 {out_path}")
        if a.script == "v1":
            print(f"[下一步] 請執行：python src/exp004.py --input {raw_out}")
        else:
            print(f"[下一步] 請執行：python src/exp005.py --v2 {raw_out}")
    finally:
        clear_symmetric_netem(client_iface, server_iface, setup_script=setup_script)
        run_compose(["down"], check=False)

    return 0


if __name__ == "__main__":
    sys.exit(main())
