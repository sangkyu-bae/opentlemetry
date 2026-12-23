---
name: deploy-infra
description: 관측 인프라(OTel Collector, Tempo, Prometheus, Loki, Grafana, PostgreSQL, Kafka)를 docker compose 로 띄우거나 내린다. 서비스 3개는 포함하지 않는다.
argument-hint: "[up | noise | down]"
disable-model-invocation: true
---

# 관측 인프라 배포

인자: `$ARGUMENTS` (비어 있으면 `up`)

| 인자 | 동작 |
|---|---|
| `up` | 기본 Collector 설정(`config.yaml`)으로 인프라 기동 |
| `noise` | 실험 005의 노이즈 필터 설정(`config-noise.yaml`)으로 Collector 기동 |
| `down` | 인프라와 서비스 컨테이너를 모두 내림 (데이터 삭제됨) |

모든 명령은 저장소 루트에서 Bash 도구(Git Bash 문법)로 실행한다.

## 1. 사전 확인
1. `docker info --format '{{.ServerVersion}}'` 가 실패하면 Docker Desktop이 꺼져 있다. 사용자에게 켜 달라고 하고 멈춘다.

## 2-a. `up`
```bash
docker compose -f infra/docker-compose.yml up -d
```

## 2-b. `noise`
```bash
OTELCOL_CONFIG=config-noise.yaml docker compose -f infra/docker-compose.yml up -d
docker inspect otel-lab-otel-collector-1 --format '{{json .Args}}'   # config-noise.yaml 인지 확인
```
작업이 끝나면 기본 설정으로 되돌려야 한다는 점을 사용자에게 알린다: `docker compose -f infra/docker-compose.yml up -d otel-collector`

## 2-c. `down`
- 실행 전에 **사용자에게 확인**한다. Tempo, Loki, Prometheus, PostgreSQL은 볼륨이 없어서 저장된 trace, 로그, 주문 데이터가 모두 사라진다.
- 확인을 받으면 서비스 profile까지 포함해 내린다.
```bash
docker compose -f infra/docker-compose.yml --profile apps down
```

## 3. 검증 (`up`, `noise`)
1. `docker compose -f infra/docker-compose.yml ps --format '{{.Service}}\t{{.State}}\t{{.Health}}'`
   - 7개 서비스가 모두 `running`이어야 하고, `postgres`와 `kafka`는 `healthy`여야 한다. Kafka는 healthy가 되기까지 30초 정도 걸릴 수 있으니 5초 간격으로 다시 확인한다 (최대 2분).
2. `docker compose -f infra/docker-compose.yml logs otel-collector --tail 50`에 `Everything is ready`가 있어야 한다. `error`가 있으면 그 줄을 보여 주고 멈춘다.
3. `curl -s -o /dev/null -w '%{http_code}' localhost:3000/api/health` 가 `200`이어야 한다.

## 4. 보고
- 성공 여부, Collector 설정 파일(config.yaml / config-noise.yaml)
- 접속 주소: Grafana http://localhost:3000, Tempo :3200, Prometheus :9090, Loki :3100, Collector OTLP :4317/:4318, PostgreSQL :5432, Kafka :9092
- 다음 단계: 서비스까지 띄우려면 `/deploy-apps`, 한 번에 하려면 `/deploy-all`
