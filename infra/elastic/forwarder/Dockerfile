# 코드는 볼륨으로 넣는다. 여기에는 Kafka 클라이언트만 있다 (Alpine 용으로는 배포되지 않는다)
FROM python:3.13-slim
RUN pip install --no-cache-dir --root-user-action=ignore confluent-kafka==2.16.2
