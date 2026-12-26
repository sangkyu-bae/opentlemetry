#!/bin/bash
# VM 안에서 한 번 실행(cloud-init runcmd): Tetragon 과 Collector 를 systemd 서비스로 설치한다.
set -euxo pipefail
. /payload/env
echo "${GATEWAY_IP} otel-collector" >> /etc/hosts

tar -xzf /payload/tetragon.tar.gz -C /tmp
cd /tmp/tetragon-v*/ && ./install.sh
install -D -m 644 -t /etc/tetragon/tetragon.tp.d /payload/policies/*.yaml
systemctl enable tetragon
systemctl restart tetragon

install -m 755 /payload/otelcol-contrib /usr/local/bin/otelcol-contrib
install -D -m 644 /payload/collector.yaml /etc/otelcol/config.yaml
install -D -m 644 /payload/login.yaml /etc/otelcol/login.yaml
cat > /etc/systemd/system/otelcol.service <<'UNIT'
[Unit]
Description=OpenTelemetry Collector (ebpf lab)
After=network-online.target tetragon.service
Wants=network-online.target
[Service]
Environment=EBPF_HOST_NAME=target-vm
# %b = 부팅 ID
Environment=EBPF_BOOT_ID=%b
ExecStart=/usr/local/bin/otelcol-contrib --config=/etc/otelcol/config.yaml --config=/etc/otelcol/login.yaml
Restart=on-failure
[Install]
WantedBy=multi-user.target
UNIT
# 실험 011: 조용한 서버는 5분 가까이 이벤트가 없다. 30초마다 프로세스를 하나 실행해서 "조용함"과 "감시가 끊김"을 구분한다
cat > /etc/systemd/system/ebpf-heartbeat.service <<'UNIT'
[Service]
Type=oneshot
ExecStart=/bin/true ebpf-heartbeat
UNIT
cat > /etc/systemd/system/ebpf-heartbeat.timer <<'UNIT'
[Timer]
OnActiveSec=0
OnUnitActiveSec=30s
AccuracySec=1s
[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload
systemctl enable --now otelcol ebpf-heartbeat.timer
touch /var/lib/ebpf-lab-ready
