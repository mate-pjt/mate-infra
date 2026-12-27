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

계정은 `ops/database/prod-roles.sql`로 만든다.

## 백업

pgBackRest가 전체 백업과 5분 이내의 변경 기록을 암호화해 저장한다.

```bash
docker exec -u postgres mate-prod-postgres pgbackrest --stanza=mate --type=full backup
docker exec -u postgres mate-prod-postgres pgbackrest --stanza=mate check
docker exec -u postgres mate-prod-postgres pgbackrest --stanza=mate info
```

- 지금 저장 위치는 같은 서버의 `mate_prod_postgres_backup` 볼륨이다. **서버 디스크가 고장 나면 함께 사라지므로, S3 저장소를 연결하기 전에는 운영으로 전환하지 않는다.**
- 백업 암호는 `/etc/mate/prod/postgres/pgbackrest.conf`에 있다. 잃으면 백업을 풀 수 없으므로 전환 전에 서버 밖에도 보관한다.
