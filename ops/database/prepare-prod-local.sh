#!/bin/bash
# mate-service 운영 DB의 관리자 암호, TLS 인증서, 백업 설정을 만든다. root로 한 번 실행한다.
# 비밀값은 출력하지 않는다. 이미 만든 것이 있으면 아무것도 바꾸지 않고 멈춘다.
# 앱은 ca.crt로 서버를 확인한다. CA 키는 서명 직후 지우므로 갱신할 때는 CA부터 다시 만든다.
set -euo pipefail
umask 077
here=$(cd "$(dirname "$0")" && pwd)
target=/etc/mate/prod/postgres
[ "$(id -u)" = 0 ] || { echo "root로 실행한다" >&2; exit 1; }
[ ! -e "$target" ] || { echo "$target 이 이미 있어 멈춘다" >&2; exit 1; }
work=$(mktemp -d /etc/mate/prod/.postgres.XXXXXX)
trap 'rm -rf "$work"' EXIT
cd "$work"
openssl rand -hex 32 > password
openssl req -x509 -newkey rsa:3072 -nodes -sha256 -days 3650 -subj "/CN=mate-prod-postgres CA" \
  -addext "keyUsage=critical,keyCertSign,cRLSign" -keyout ca.key -out ca.crt 2>/dev/null
openssl req -newkey rsa:3072 -nodes -sha256 -subj "/CN=localhost" -keyout server.key -out server.csr 2>/dev/null
printf 'basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\nsubjectAltName=DNS:localhost,IP:127.0.0.1\n' > ext
openssl x509 -req -sha256 -days 3650 -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial -extfile ext -out server.crt 2>/dev/null
openssl verify -CAfile ca.crt server.crt >/dev/null
rm -f ca.key ca.srl server.csr ext
cp "$here/prod-local-pg_hba.conf" pg_hba.conf
# 백업은 암호화해서 저장한다. 이 암호를 잃으면 백업을 풀 수 없으므로 서버 밖에도 보관해야 한다.
# 다른 프로세스가 볼 수 있는 명령 인자에 암호를 넣지 않도록 셸 안에서만 바꾼다.
cipher=$(openssl rand -hex 32)
while IFS= read -r line; do printf '%s\n' "${line/@CIPHER@/$cipher}"; done \
  < "$here/prod-local-pgbackrest.conf" > pgbackrest.conf
unset cipher
# 디렉터리는 root만 들어갈 수 있고, 파일은 컨테이너의 postgres(GID 999)가 읽는다.
chown root:999 password server.key server.crt pg_hba.conf pgbackrest.conf
chmod 640 password server.key pgbackrest.conf
chmod 644 server.crt ca.crt pg_hba.conf
chmod 700 "$work"
mv "$work" "$target"
trap - EXIT
echo "PASS: $target 준비"
