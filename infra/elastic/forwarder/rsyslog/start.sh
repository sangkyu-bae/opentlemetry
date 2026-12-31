# 시험용 인증서를 처음 뜰 때 만든다. 저장소에는 넣지 않는다
set -e
cd /certs
if [ ! -f client.key ]; then
  openssl req -x509 -newkey rsa:2048 -nodes -days 365 -subj "/CN=lab-ca" -addext "keyUsage=critical,keyCertSign,cRLSign" -keyout ca.key -out ca.crt
  for who in server client; do
    openssl req -newkey rsa:2048 -nodes -subj "/CN=$who" -keyout $who.key -out $who.csr
    printf "subjectAltName=DNS:syslog\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=${who}Auth\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n" > $who.ext
    openssl x509 -req -days 365 -in $who.csr -CA ca.crt -CAkey ca.key -CAcreateserial -extfile $who.ext -out $who.crt
  done
fi
rm -f /run/rsyslogd.pid   # 강제로 죽인 뒤 다시 뜰 때 남아 있다
exec rsyslogd -n
