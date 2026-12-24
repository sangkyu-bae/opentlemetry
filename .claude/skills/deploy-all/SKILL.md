---
name: deploy-all
description: 관측 인프라와 서비스 3개를 docker compose 로 한 번에 띄우고 스모크 테스트까지 실행한다. /deploy-infra 와 /deploy-apps 를 순서대로 수행하는 것과 같다.
argument-hint: "[micrometer | agent] [scheduled]"
disable-model-invocation: true
---

# 전체 배포 (인프라 + 서비스 + 스모크 테스트)

인자: `$ARGUMENTS`
- 계측 모드: `micrometer`(기본) 또는 `agent`
- `scheduled`가 있으면 스케줄 작업을 켠다

모든 명령은 저장소 루트에서 Bash 도구(Git Bash 문법)로 실행한다.
각 단계의 자세한 확인 방법은 `.claude/skills/deploy-infra/SKILL.md`, `.claude/skills/deploy-apps/SKILL.md`를 따른다.

## 1. 사전 확인
1. `docker info --format '{{.ServerVersion}}'`가 실패하면 Docker Desktop을 켜 달라고 하고 멈춘다.
2. 8091~8093을 로컬 JVM 프로세스가 쓰고 있으면 알리고 멈춘다 (`/deploy-apps`의 1-2와 같음).

## 2. 기동
인프라와 서비스를 한 명령으로 올린다. compose의 `depends_on`이 PostgreSQL·Kafka healthy를 기다린 뒤 서비스를 띄운다.
```bash
OTEL_MODE=<모드> APP_SCHEDULED_ENABLED=<true|false> \
  docker compose -f infra/docker-compose.yml --profile apps up -d --build
```
첫 빌드는 몇 분 걸리므로 백그라운드로 실행하고 끝나면 이어서 진행한다.

## 3. 검증
1. 인프라: `/deploy-infra`의 3절 (7개 running, Collector `Everything is ready`, Grafana 200)
2. 서비스: `/deploy-apps`의 3-1절 (3개 healthy)
3. 스모크:
   ```bash
   python -I scripts/compose_smoke.py --mode <모드> --async [--scheduled]
   ```

## 4. 보고
- 단계별 결과 표 (인프라 / 서비스 / 스모크)
- 주문 trace의 span 목록
- 접속 주소와 Grafana에서 trace 보는 방법
- 종료 방법: 서비스만 `/deploy-apps stop`, 전부 `/deploy-infra down` (데이터 삭제됨)
