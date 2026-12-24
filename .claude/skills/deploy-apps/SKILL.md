---
name: deploy-apps
description: order/inventory/notification 서비스를 docker compose(profile apps)로 빌드해 띄운다. 계측 모드(micrometer|agent)를 고르고, 스모크 테스트로 trace 전파까지 확인한다. 관측 인프라가 먼저 떠 있어야 한다.
argument-hint: "[micrometer | agent] [scheduled] | stop"
disable-model-invocation: true
---

# 서비스 배포 (docker compose)

인자: `$ARGUMENTS`
- 계측 모드: `micrometer`(기본) 또는 `agent`
- `scheduled`가 있으면 실험 004의 스케줄 작업을 켠다 (`APP_SCHEDULED_ENABLED=true`)
- `stop`이면 서비스 컨테이너만 내린다 (인프라는 유지)

모든 명령은 저장소 루트에서 Bash 도구(Git Bash 문법)로 실행한다.

## 1. 사전 확인
1. 인프라가 떠 있는지 확인한다: `docker compose -f infra/docker-compose.yml ps --format '{{.Service}} {{.State}}'`
   - `otel-collector`, `postgres`, `kafka`가 running이 아니면 `/deploy-infra`를 먼저 실행하라고 안내하고 멈춘다.
2. 로컬 JVM으로 띄운 서비스가 8091~8093을 쓰고 있지 않은지 확인한다 (bootRun, 실험 하네스와 포트가 같음).
   ```bash
   netstat -ano | grep LISTENING | grep -E ':(8091|8092|8093) '
   ```
   - 결과가 있으면 compose 컨테이너인지(`docker compose ... ps`) 로컬 프로세스인지 구분한다. 로컬 프로세스면 사용자에게 알리고 멈춘다. 직접 종료하지 않는다.

## 2-a. 배포
```bash
OTEL_MODE=<모드> APP_SCHEDULED_ENABLED=<true|false> \
  docker compose -f infra/docker-compose.yml --profile apps up -d --build
```
- 첫 빌드는 Docker 안에서 Gradle과 의존성을 받느라 몇 분 걸린다. 명령은 백그라운드로 실행하고 끝나면 이어서 진행한다.
- 이미지는 모드별 태그로 만들어진다: `otel-lab/<서비스>:<모드>`. 모드를 바꾸면 컨테이너가 새 이미지로 다시 만들어진다.

## 2-b. `stop`
```bash
docker compose -f infra/docker-compose.yml --profile apps rm -sf order-service inventory-service notification-service
```

## 3. 검증 (배포한 경우)
1. 상태: `docker compose -f infra/docker-compose.yml --profile apps ps --format '{{.Service}}\t{{.State}}\t{{.Health}}'`
   - 서비스 3개가 `healthy`가 될 때까지 5초 간격으로 확인한다 (최대 3분).
   - `restarting`이나 `exited`가 보이면 `docker compose -f infra/docker-compose.yml logs <서비스> --tail 100`를 보여 주고 원인을 요약한다.
2. 스모크 테스트:
   ```bash
   python -I scripts/compose_smoke.py --mode <모드> --async [--scheduled]
   ```
   - `scheduled` 인자가 있을 때만 `--scheduled`를 붙인다.
   - 종료 코드 0(PASS)이면 성공이다. FAIL이면 실패한 항목과 출력된 span 목록을 그대로 보여 준다.

## 4. 보고
- 계측 모드, 스케줄 작업 여부, 스모크 결과(PASS/FAIL, 통과 항목 수)
- 주문 trace의 span 목록 (스모크 출력에서 인용)
- 확인 방법: Grafana http://localhost:3000 → Explore → Tempo → `{ resource.service.name = "order-service" }`
- 모드별로 볼 점: micrometer는 콘솔 로그에 traceId가 찍히고, agent는 Loki(`{service_name="order-service"}`)에서 확인한다
