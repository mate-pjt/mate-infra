# Backend CI에서 검증한 bootJar를 app.jar로 넣은 별도 빌드 컨텍스트를 사용한다.
# 빌드 컨텍스트: app.jar + 이 디렉터리의 Dockerfile, .dockerignore
FROM eclipse-temurin:21-jre-jammy@sha256:eebd356ad7358b7094758e5787a6726f332917cfd56feab6457c56dab895cdbf AS runtime-base

ARG TARGETARCH
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*
# AWS 공식 배포 URL과 체크섬을 함께 고정한다. 버전 변경 시 둘 다 검토한다.
RUN case "$TARGETARCH" in \
      amd64) arch=X86_64; checksum=beec9ed1c492d93db809890f16713e3556353294b823c2184ad4e891f1b2b54d ;; \
      arm64) arch=Aarch64; checksum=3d131aa888cd56da446f9c6bb460b1f0569f6c7edc74eae6193a2fe3928883ba ;; \
      *) exit 1 ;; \
    esac \
    && curl --fail --silent --show-error --location \
      "https://rolesanywhere.amazonaws.com/releases/1.8.5/$arch/Linux/Amzn2023/aws_signing_helper" \
      --output /usr/local/bin/aws_signing_helper \
    && printf '%s  /usr/local/bin/aws_signing_helper\n' "$checksum" | sha256sum --check --status \
    && chmod 755 /usr/local/bin/aws_signing_helper \
    && /usr/local/bin/aws_signing_helper version
RUN groupadd --gid 10001 mate && useradd --uid 10001 --gid 10001 --no-create-home mate

FROM runtime-base AS application
WORKDIR /app
COPY --chown=10001:10001 app.jar /app/app.jar
USER 10001:10001
# 셸/설정 로더 없이 Java를 실행해 컨테이너의 종료 신호를 직접 받는다.
ENTRYPOINT ["java", "-XX:MaxRAMPercentage=65.0", "-XX:+ExitOnOutOfMemoryError", "-jar", "/app/app.jar"]
