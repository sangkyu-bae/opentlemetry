#!/bin/sh
# 컨테이너 안에서 실행: VM 디스크와 cloud-init 설정을 만들고 QEMU 를 띄운다.
set -e
cd /vm
if [ ! -f disk.qcow2 ]; then
  # 실험용 일회용 SSH 키. client 컨테이너와 볼륨으로 나눠 쓰고 vm-down 때 지워진다
  rm -f /keys/id /keys/id.pub
  ssh-keygen -q -t ed25519 -N '' -C ebpf-lab -f /keys/id
  # VM 의 systemd-resolved 는 점이 없는 이름을 DNS 로 묻지 않아서 주소를 직접 넘긴다
  echo "GATEWAY_IP=$(getent hosts otel-collector | awk '{print $1}')" > payload/env
  genisoimage -quiet -R -V PAYLOAD -o payload.iso payload
  cat > user-data <<CFG
#cloud-config
ssh_pwauth: false
users:
  - name: appuser
    shell: /bin/bash
    sudo: "ALL=(ALL) NOPASSWD:ALL"
    ssh_authorized_keys: ["$(cat /keys/id.pub)"]
runcmd:
  - [sh, -c, "mkdir -p /payload && mount -o ro /dev/disk/by-label/PAYLOAD /payload && bash /payload/setup.sh"]
CFG
  printf 'instance-id: ebpf-lab\nlocal-hostname: target-vm\n' > meta-data
  cloud-localds seed.img user-data meta-data
  qemu-img create -q -f qcow2 -b base.img -F qcow2 disk.qcow2 16G
fi
# docker 네트워크 안에만 열린다. 22: SSH, 80: nginx(실험 015), 81: Docker, 82~84: k8s(실험 017)
# 다른 컨테이너에서 접속하면 VM 에 그 컨테이너의 IP 가 그대로 보인다
exec qemu-system-x86_64 -enable-kvm -cpu host -smp 2 -m 3072 \
  -display none -monitor none -serial stdio \
  -drive file=disk.qcow2,if=virtio \
  -drive file=seed.img,if=virtio,format=raw,readonly=on \
  -drive file=payload.iso,media=cdrom,readonly=on \
  -netdev user,id=n0,hostfwd=tcp::22-:22,hostfwd=tcp::80-:80,hostfwd=tcp::81-:81,hostfwd=tcp::82-:30082,hostfwd=tcp::83-:30083,hostfwd=tcp::84-:84 -device virtio-net-pci,netdev=n0
