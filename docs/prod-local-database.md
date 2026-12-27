# 서버의 운영 DB

AWS RDS(`mate-prod-postgres`, 메모리 1GB)가 2026-12-27에 세 번 멈춰, 당분간 `mate-service`의 PostgreSQL을 운영 DB로 쓰기로 했다.
이 문서는 DB를 만들고 백업하는 절차다. 앱의 접속 주소를 바꾸는 일은 별도로 승인받아 진행한다.

## 구성

- 컨테이너 `mate-prod-postgres`, 접속 주소는 서버 안의 `localhost:25432`뿐이다. 메모리는 3GB까지 쓴다.
- 앱(`mate_prod_app`)과 읽기 전용(`mate_prod_readonly`) 계정은 암호화 연결로만 들어온다. 관리자는 컨테이너 안에서만 쓴다.
- 앱은 `/etc/mate/prod/postgres/ca.crt`로 서버를 확인한다(`sslmode=verify-full`). 인증서 유효 기간은 10년이다.

## 만들기

mate-dev에서 이미지를 만들어 옮긴다. 운영 서버에서는 빌드하지 않는다.

```bash
docker build -t mate-prod-postgres:16.15-pgbackrest2.60.2 ops/postgres
docker save mate-prod-postgres:16.15-pgbackrest2.60.2 | gzip -1 | ssh mate-service docker load
```

mate-service에서 한 번만 실행한다. 암호·인증서·백업 설정이 이미 있으면 멈춘다.

```bash
sudo ops/database/prepare-prod-local.sh
sudo docker compose -p mate-prod-db -f ops/compose/prod-database.yaml up -d
docker exec -u postgres mate-prod-postgres pgbackrest --stanza=mate stanza-create
```

계정을 만들고, 같은 Flyway 버전인 테스트 DB에서 구조만 가져온다. 외래키는 자료를 다 옮긴 뒤에 걸어, 빠진 자료가 없는지 함께 확인한다.

```bash
new="docker exec -i mate-prod-postgres"
$new psql -X -U mate_admin -d mate_prod < ops/database/prod-roles.sql
$new psql -X -U mate_admin -d mate_prod < ops/database/prod-local-roles.sql
docker exec mate-test-postgres pg_dump -Fc -U mate_test_admin -d mate_test -n public --schema-only --no-owner --no-acl > schema.dump
$new sh -c 'cat > /tmp/schema.dump && pg_restore -l /tmp/schema.dump > /tmp/all.list
  grep -v -e "FK CONSTRAINT" -e " SCHEMA - public" -e "COMMENT - SCHEMA public" /tmp/all.list > /tmp/tables.list
  grep "FK CONSTRAINT" /tmp/all.list > /tmp/fk.list' < schema.dump
restore="pg_restore -U mate_admin -d mate_prod --role=mate_prod_app --no-owner --exit-on-error"
$new $restore -L /tmp/tables.list /tmp/schema.dump   # 자료를 옮기기 전
$new $restore -L /tmp/fk.list /tmp/schema.dump       # 자료를 모두 옮긴 뒤
```

테스트 DB에만 따로 만든 함수·트리거가 섞이지 않았는지, 외래키까지 건 뒤 AWS와 비교한다. 결과가 한 줄이라도 다르면 전환하지 않는다.

```bash
python3 ops/database/prod-sql.py "$(cat ops/database/schema-fingerprint.sql)" | grep -oE '(col|idx|con|trg|fun|rel|ext)\|.*' | sed 's/ *$//' > aws.txt
ssh mate-service docker exec -i mate-prod-postgres psql -X -At -U mate_admin -d mate_prod < ops/database/schema-fingerprint.sql > new.txt
diff aws.txt new.txt
```

읽기 전용 계정은 mate-dev에서 `python3 ops/database/share-prod-local-readonly.py`를 실행해 AWS와 같은 비밀번호와 표 권한을 준다.

## 자료 옮기기

- 읽기 전용 계정이 읽는 표는 mate-dev에서 달라진 묶음만 비교해 옮긴다.
- 로그인 정보가 든 표와 번호표는 사용자 Mac에서 `python3 ops/database/copy-prod-secrets.py --apply`로 옮긴다. 앱 계정 비밀번호도 같은 값으로 맞춘다.
- 전환할 때는 앱을 멈춘 뒤 두 가지를 한 번 더 실행하고, `PASS`가 나온 것을 확인한다.

## 백업

pgBackRest가 5분 이내의 변경 기록을 계속 저장하고, 매일 03:40에 백업한다. 일요일은 전체, 나머지 날은 바뀐 부분만 저장한다. 어느 날이든 원하는 시각으로 복구할 수 있다.

```bash
sudo install -D -m 755 ops/database/backup-prod-local.sh /opt/mate/ops/database/backup-prod-local.sh
sudo install -m 644 ops/systemd/mate-prod-db-backup.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now mate-prod-db-backup.timer
sudo systemctl start mate-prod-db-backup.service   # 첫 백업
docker exec -u postgres mate-prod-postgres pgbackrest --stanza=mate info
```

- 처음에는 같은 서버의 `mate_prod_postgres_backup` 볼륨에만 저장한다. 서버 디스크가 고장 나면 함께 사라진다.
- S3 버킷과 계정은 Pulumi `prod`의 `DatabaseBackup`이 만든다. 그다음 사용자 Mac에서 `python3 ops/database/connect-prod-backup.py --apply`를 한 번 실행하면 S3를 연결하고 첫 전체 백업까지 만든다. **여기서 `PASS`가 나오기 전에는 운영으로 전환하지 않는다.**
- 백업 암호는 서버의 `/etc/mate/prod/postgres/pgbackrest.conf`와 SSM `/mate/prod/database-backup/cipher`에 있다. 둘 다 잃으면 백업을 풀 수 없다.
- 백업 계정은 지운 파일의 이전 버전을 없앨 수 없다. 잘못 지워도 14일 안에는 되살린다.
