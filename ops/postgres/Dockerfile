# 운영 DB 이미지. 공식 PostgreSQL에 백업 도구(pgBackRest)만 더한다. mate-dev에서 빌드해 mate-service로 옮긴다.
FROM postgres:16-bookworm@sha256:bb3e1a57e5407e0a5280b4211980a5e537f4abd234a87014ac979849a78dd825
RUN apt-get update \
    && apt-get install -y --no-install-recommends pgbackrest=2.60.2-1.pgdg12+1 ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && install -d -o postgres -g postgres -m 750 /var/lib/pgbackrest /var/log/pgbackrest /var/spool/pgbackrest
