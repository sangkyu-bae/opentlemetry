# syntax=docker/dockerfile:1
# 서비스 공용 이미지 (docker compose --profile apps 에서 사용).
#   build args: SERVICE   = order-service | inventory-service | notification-service
#               OTEL_MODE = micrometer | agent  (계측 모드에 따라 jar 의 의존성 자체가 다르다: CLAUDE.md 3절)

FROM eclipse-temurin:21-jdk AS build
WORKDIR /workspace
COPY gradlew settings.gradle.kts build.gradle.kts ./
COPY gradle gradle
COPY common common
COPY order-service order-service
COPY inventory-service inventory-service
COPY notification-service notification-service
ARG OTEL_MODE=micrometer
# 이 stage 는 OTEL_MODE 만 입력으로 받아 서비스 3개의 jar 를 한 번에 만든다.
# 서비스마다 입력이 같으므로 BuildKit 이 한 번만 실행하고 세 이미지가 결과를 공유한다
# (서비스별로 따로 빌드하면 같은 Gradle 캐시를 동시에 잡으려다 lock timeout 이 난다).
RUN --mount=type=cache,target=/root/.gradle,sharing=locked \
    sh gradlew --no-daemon -q bootJar -PotelMode=${OTEL_MODE} \
 && mkdir -p /agent \
 && if [ "${OTEL_MODE}" = "agent" ]; then \
      AGENT=$(sh gradlew --no-daemon -q printAgentPath) \
      && cp "$AGENT" /agent/opentelmetry-javaagent.jar \
      && wc -c < /agent/opentelmetry-javaagent.jar; \
    fi

FROM eclipse-temurin:21-jre
WORKDIR /app
ARG SERVICE
ARG OTEL_MODE=micrometer
ENV OTEL_MODE=${OTEL_MODE}
COPY --from=build /workspace/${SERVICE}/build/libs/${SERVICE}-${OTEL_MODE}.jar /app/app.jar
COPY --from=build /agent/ /agent/
COPY docker/entrypoint.sh /entrypoint.sh
ENTRYPOINT ["sh", "/entrypoint.sh"]
