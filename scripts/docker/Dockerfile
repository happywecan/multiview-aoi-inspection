FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends iproute2 ethtool \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 重用既有 scripts/netem/ 的量測與 tc 設定腳本
COPY netem/vm_client.py netem/vm_server.py netem/setup_netem.sh netem/setup_netem_v2.sh /app/scripts/netem/

# Windows checkout 可能產生 CRLF，轉為 LF 並設定可執行權限
RUN sed -i 's/\r$//' /app/scripts/netem/setup_netem.sh /app/scripts/netem/setup_netem_v2.sh \
    && chmod 755 /app/scripts/netem/setup_netem.sh /app/scripts/netem/setup_netem_v2.sh \
    && chmod 644 /app/scripts/netem/vm_client.py /app/scripts/netem/vm_server.py
