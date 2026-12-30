# 실험 017: 컨테이너로 띄울 취약한 앱과, 앱 이미지를 고치지 않고 Agent 를 끼워 넣을 때 쓰는 이미지
# scripts/container_lab.py 가 jar 를 모아서 빌드한다 (저장소의 .dockerignore 가 build 폴더를 빼기 때문)
ARG BASE=eclipse-temurin:21-jre
FROM busybox:1.37.0 AS agent
COPY agent.jar extension.jar /otel/

FROM ${BASE} AS app
COPY app.jar /app.jar
USER 33:33
ENTRYPOINT ["java", "-jar", "/app.jar"]
