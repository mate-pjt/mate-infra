# 운영 DB 읽기 전용 조회

분석·장애 조사용으로 운영 DB(`mate_prod`)를 읽기만 하는 계정과 조회 명령이다. 2026-12-12 사용자 결정으로 mate-dev의 Claude 세션도 같은 계정을 쓴다.

## 계정 `mate_prod_readonly`

- SELECT만 있다. 쓰기는 DB가 거절하고, 기본으로 읽기 전용 트랜잭션·`statement_timeout=60s`가 걸린다.
- 모든 표를 읽을 수 있다. 로그인 비밀(비밀번호 해시·세션·인증 토큰)이 든 표 8개(`readonly-prod.py`의 `SECRET_TABLES`)만 뺀다. 이런 표가 새로 생기면 목록에 더한다. 뷰는 비밀 표를 감쌀 수 있어 주지 않는다(일반·파티션 표만).
- 비밀번호는 자동 생성해 SSM SecureString `/mate/prod/readonly/password`에만 둔다. 사람은 외우지 않는다.

## 만들기·비밀번호 바꾸기 (사용자 Mac, 승인 필요)

mate-admin AWS 프로필과 WireGuard가 연결된 Mac에서 실행한다. 다시 실행하면 비밀번호를 바꾸고 표 권한을 새로 맞춘다. 새 수집 표가 생기면 다시 실행한다.

```bash
curl -sfo /tmp/rds-global-bundle.pem https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem
python3 ops/database/readonly-prod.py --ca-bundle /tmp/rds-global-bundle.pem --share-with-mate-dev --apply
```

`--share-with-mate-dev`는 같은 비밀번호를 mate-dev `~/.config/mate/prod-readonly.env`(권한 600)에 넣는다. 빼면 Mac에서만 쓴다.

2026-12-28부터 운영 DB는 mate-service 안의 서버 DB(`mate-prod-postgres`)다. `readonly-prod.py`는 AWS DB의 비밀번호만 바꾸므로, 실행한 뒤 mate-dev에서 같은 비밀번호를 서버 DB에도 넣는다. 이 단계를 빼면 SSM 값과 서버 DB 비밀번호가 달라 조회가 거절된다.

```bash
python3 ops/database/share-prod-local-readonly.py
```

## 조회

```bash
python3 ops/database/prod-sql.py "select count(*) from bid_notices"
python3 ops/database/prod-sql.py            # Mac: psql 대화형 창
```

- Mac: SSM에서 비밀번호를 받고 mate-service로 SSH 터널을 열어 로컬 psql로 서버 DB에 접속한다(TLS `verify-full`).
- mate-dev: `~/.config/mate/prod-readonly.env`가 있으면 mate-service에서 `postgres:16` 이미지 psql로 서버 DB(`localhost:25432`)에 접속한다. 비밀번호는 ssh 표준 입력으로만 넘긴다.

## 끄기

서버 DB 접근을 바로 끊으려면 mate-service에서 아래를 실행한다. 다시 허용할 때는 위의 두 단계를 다시 한다.

```bash
docker exec -i mate-prod-postgres psql -X -U mate_admin -d mate_prod <<'SQL'
ALTER ROLE mate_prod_readonly NOLOGIN;
SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = 'mate_prod_readonly';
SQL
```

AWS DB에서 mate-dev 접근만 끊으려면 mate-dev의 `~/.config/mate/prod-readonly.env`를 지우고 Mac에서 `readonly-prod.py`를 `--share-with-mate-dev` 없이 다시 실행해 비밀번호를 바꾼다. 스크립트는 비밀번호를 바꾼 뒤 이 계정의 기존 연결도 끊는다. 계정을 없애려면 관리자로 `DROP OWNED BY mate_prod_readonly; DROP ROLE mate_prod_readonly;`를 실행한다.
