# 서버 운영 DB의 S3 백업

서버의 운영 DB(`mate-prod-postgres` 컨테이너) 백업을 S3에도 보관한다. 서버 디스크가 고장 나도 복구할 수 있게 하기 위해서다.

1. 사용자 Mac에서 새로 생기는 자원을 확인한 뒤 적용한다. 버킷 1개와 그 버킷만 쓰는 IAM 계정 1개가 생긴다.

```bash
AWS_PROFILE=mate-admin pulumi preview --stack prod --diff
AWS_PROFILE=mate-admin MATE_INFRA_APPROVED_APPLY=prod pulumi up --stack prod
```

2. 같은 Mac에서 `python3 ops/database/connect-prod-backup.py --apply`를 실행한다. S3를 연결하고 첫 전체 백업까지 만든다. **`PASS`가 나오기 전에는 운영으로 전환하지 않는다.**

- 백업 암호는 서버의 `/etc/mate/prod/postgres/pgbackrest.conf`와 SSM `/mate/prod/database-backup/cipher`에 있다. 둘 다 잃으면 백업을 풀 수 없다.
- 백업 계정은 지운 파일의 이전 버전을 없앨 수 없다. 잘못 지워도 14일 안에는 되살린다.
- 서버를 새로 만들어 백업 암호가 바뀌었으면 예전 S3 백업과 연결되지 않고 멈춘다. SSM의 예전 암호는 그대로 남으므로, 그 암호를 서버 설정에 넣고 복구한다.
