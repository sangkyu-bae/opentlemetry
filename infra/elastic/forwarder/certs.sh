# 시험용 인증서를 한 번만 만든다. 저장소에는 넣지 않는다. 만료되거나 믿을 수 없는 것도 일부러 만든다 (실험 019)
set -e
cd /certs
[ -f done-019 ] && exit 0
rm -rf ./*

ca() {
  openssl req -x509 -newkey rsa:2048 -nodes -days 365 -subj "/CN=$1" -addext "keyUsage=critical,keyCertSign,cRLSign" -keyout $1.key -out $1.crt 2>/dev/null
}
issue() {  # 파일 이름, CN, serverAuth 또는 clientAuth, 유효 기간(일)
  openssl req -newkey rsa:2048 -nodes -subj "/CN=$2" -keyout $1.key -out $1.csr 2>/dev/null
  printf "subjectAltName=DNS:syslog,DNS:upstream-tls,DNS:alert-kafka\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=$3\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n" > $1.ext
  openssl x509 -req -days $4 -in $1.csr -CA ca.crt -CAkey ca.key -CAcreateserial -extfile $1.ext -out $1.crt 2>/dev/null
}

ca ca
ca other-ca
issue server server serverAuth,clientAuth 365   # Kafka 는 자기 자신에게도 이 인증서로 접속한다
issue server-expired server serverAuth 0
issue client client clientAuth 365
issue client-expired client clientAuth 0
issue admin admin clientAuth 365                # 시험 스크립트가 Kafka 의 권한을 바꿀 때 쓴다
cat server.key server.crt ca.crt > kafka.pem
chown 1000 kafka.pem && chmod 400 kafka.pem     # Kafka 컨테이너의 사용자만 읽는다
sleep 1                                         # 유효 기간이 0일인 인증서는 1초 뒤에 만료된다
touch done-019
