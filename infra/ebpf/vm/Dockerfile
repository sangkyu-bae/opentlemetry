# 실험 009: 컨테이너 안에서 KVM VM(Ubuntu 24.04)을 띄운다. 커널이 따로 있어서 PID 네임스페이스가 최상위다.
# 빌드 컨텍스트는 infra/ebpf (collector.yaml 과 policies 를 컨테이너 실험과 같이 쓴다)
FROM otel/opentelemetry-collector-contrib:0.167.0 AS otelcol

FROM ubuntu:24.04
RUN apt-get update \
 && apt-get install -y --no-install-recommends qemu-system-x86 qemu-utils cloud-image-utils genisoimage openssh-client \
 && rm -rf /var/lib/apt/lists/*
ADD --checksum=sha256:ce8aacfc51dca2628edf87901336f21d0443bb9961d8523e727f33d76c2c77e2 \
    https://cloud-images.ubuntu.com/releases/noble/release-20261213/ubuntu-24.04-server-cloudimg-amd64.img /vm/base.img
ADD --checksum=sha256:e88691c5f05a2a61aba58974a080603050b924c7f13ecc06f3d05172feb05f59 \
    https://github.com/cilium/tetragon/releases/download/v1.8.0/tetragon-v1.8.0-amd64.tar.gz /vm/payload/tetragon.tar.gz
COPY --from=otelcol /otelcol-contrib /vm/payload/otelcol-contrib
COPY collector.yaml vm/login.yaml vm/setup.sh /vm/payload/
COPY policies /vm/payload/policies
COPY vm/run.sh /run.sh
ENTRYPOINT ["sh", "/run.sh"]
