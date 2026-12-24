#!/bin/sh
# OTEL_MODE 에 맞춰 Spring 프로파일과 Java Agent 부착을 결정한다 (scripts/experiment.py, bootRun 과 같은 규칙).
set -e
OPTS="-Dspring.profiles.active=${OTEL_MODE}"
if [ "${OTEL_MODE}" = "agent" ]; then
  OPTS="-javaagent:/agent/opentelmetry-javaagent.jar ${OPTS}"
fi
exec java ${OPTS} ${JAVA_OPTS} -jar /app/app.jar "$@"
