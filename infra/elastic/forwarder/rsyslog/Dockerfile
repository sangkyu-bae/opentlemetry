# 실험 018: 시험용 syslog 수신 서버
FROM alpine:3.21
RUN apk add --no-cache rsyslog rsyslog-tls openssl
COPY rsyslog.conf /etc/rsyslog.conf
COPY start.sh /start.sh
CMD ["sh", "/start.sh"]
