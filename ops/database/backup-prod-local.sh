#!/bin/bash
# 서버 운영 DB를 연결된 모든 저장소(서버, S3)에 백업한다. mate-prod-db-backup.timer가 매일 실행한다.
# 일요일은 전체, 나머지 날은 전체 백업 뒤로 바뀐 부분만 저장한다. 오래된 백업도 이때 지워진다.
# 한 저장소가 실패해도 다른 저장소는 백업하고, 마지막에 실패로 끝낸다.
set -uo pipefail
conf=/etc/mate/prod/postgres/pgbackrest.conf
type=diff
[ "$(TZ=Asia/Seoul date +%u)" = 7 ] && type=full
failed=0
repos=$(sed -n 's/^repo\([0-9]\)-cipher-type=.*/\1/p' "$conf")
[ -n "$repos" ] || { echo "백업 저장소 설정을 찾지 못했다: $conf" >&2; exit 1; }
for repo in $repos; do
  docker exec -u postgres mate-prod-postgres \
    pgbackrest --stanza=mate --repo="$repo" --type="$type" backup || failed=1
done
exit "$failed"
