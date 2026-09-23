# 운영 인프라 준비 기록 — 2026-09-23

이 문서는 재작성 중인 코드와 실제 적용 상태를 구분한다. 운영 API 공개나
운영 백엔드 실행이 완료됐다는 의미가 아니다.

## 사용자와 함께 확인한 테스트 환경

- test Pulumi 적용: 6 updated, 30 unchanged.
- VM PostgreSQL/Mailpit에 loopback 및 WireGuard 주소 바인딩을 적용했다.
- Mac → VM VPN 주소의 DB/SMTP/UI TCP 접속 확인.
- VM 백엔드 green 배포 및 blue SIGTERM 종료 확인.
- VM 백엔드의 DB 세션 확인: JDBC 10개, 알림 리스너 1개.
- Mac IntelliJ dev 실행과 readiness UP 확인. dev readiness는 DB를 포함한다.
- 실제 메일 발송은 사용자 결정으로 Backend 메일 구현 작업 때 검증한다.

### IntelliJ 실행 입력

Active profiles: `dev`

```text
AWS_PROFILE=mate-admin
AWS_REGION=ap-northeast-2
MATE_RUNTIME_MAILPIT_HOST=10.60.0.2
MATE_RUNTIME_MAILPIT_PORT=1025
MATE_AUTH_HTTP_FORWARDED_HEADERS_ENABLED=false
SERVER_FORWARD_HEADERS_STRATEGY=none
```

이 설정은 프록시 없이 Mac 백엔드에 직접 접속하는 경우다. VM은 HAProxy를
신뢰하는 설정을 유지한다. OAuth callback/프론트 origin/쿠키의 전체 로그인
흐름은 별도 검증 대상이다. localhost:8080을 잡고 있던 SSH 터널은 사용자가
종료했으며 그 뒤 readiness UP을 확인했다.

## 공통 자원 보존 수정

- WorkloadTrust의 논리 이름을 기존 `identity`로 유지해 CA trust anchor 보존.
- VPN 보안 그룹/규칙 description을 기존 문자열로 유지.
- peer 블록 사이 공백을 기존 userData와 같게 유지. 빈 줄 차이로 발생했던
  VPN EC2/EIP association 교체를 제거했다.
- 최신 shared preview에서 VPN/CA/Tunnel 교체가 없음을 확인했다.
- shared/prod는 기본 preview만 허용한다. 실제 적용에는 실행 환경에서
  `MATE_INFRA_APPROVED_APPLY=<검토한 스택>`을 별도 지정해야 한다.
  이 변수는 승인 기록을 대체하지 않으며, 미리보기 검토 뒤에만 사용한다.

## 기존 자원 정리 범위

- 사용자는 비어 있는 기존 운영 DB의 삭제/재생성을 승인했다.
- 새 prod DB를 먼저 준비하고 기존 DB를 정리한다.
- Archive S3는 object version/delete marker가 없는 것으로 조회됐다.
  다만 삭제 보호 해제는 안전 검토에서 추가 승인 필요로 거절됐다.
  해당 버킷의 보호나 내용을 우회 변경하지 않았다.
- 기존 DB 전용 규칙까지 targeted destroy하면 기록된 의존성 때문에 VPN
  EC2/EIP도 삭제 대상으로 잡힌다. 해당 계획은 실행하지 않았다.
- RDS 인스턴스 하나만 대상으로 한 삭제 preview는 1 delete / 48 unchanged.
  실제 실행 여부는 아래 완료 기록에서 확인한다.
- shared 전체 up/destroy나 `--target-dependents`, 보호 무시 옵션을 사용하지 않는다.

## 운영 DB 초기화 도구

`ops/database/bootstrap-prod.py`는 새 `mate-prod-postgres`만 대상으로 한다.

- AWS 계정/DB 이름/상태/비공개 여부를 검사한다.
- public 스키마에 기존 테이블·뷰·시퀀스 등이 있으면 중단한다.
- RDS 관리자 비밀번호와 SSM 앱 비밀번호를 메모리에서만 사용한다.
- SQL에는 평문 앱 비밀번호 대신 SCRAM verifier를 전달한다.
- 전용 `mate_prod_app`에 자기 DB의 DDL/DML 권한을 부여한다. DB 관리자,
  역할 생성, 다른 DB 생성, replication, RLS 우회 권한은 부여하지 않는다.
- TLS verify-full 연결, 앱 비밀번호 인증, DDL/DML을 검사한다.
  검사용 객체 변경은 ROLLBACK한다. 실제 Flyway 스키마 적용을 대신하지 않는다.
- 기존 DB의 객체 소유권/기존 migrator 계정은 건드리지 않는다.

공개 RDS 인증서 묶음은 [AWS 공식 TLS 안내](https://docs.aws.amazon.com/ko_kr/AmazonRDS/latest/UserGuide/UsingWithRDS.SSL.html)의
서울 리전 번들을 사용한다. 인증서 검증을 끄거나 DB를 인터넷에 공개하지 않는다.

```bash
.venv/bin/python -B ops/database/bootstrap-prod.py \
  --profile mate-admin --ca-bundle /absolute/path/rds-ca-bundle.pem --apply
```

## 남아 있는 운영 애플리케이션 차단 요인

1. 자동화 환경의 VM 비대화형 SSH 인증은 거절됐다. 이후 사용자 SSH 세션에서
   운영 identity의 임시 AWS 자격 증명 발급을 확인했다(아래 기록).
2. Backend SES API 구현(MAT-233) 미완료. 현재 prod는 SMTP 설정을 필수로 요구하므로
   SES 자원을 생성했다고 운영 앱이 실행되는 것은 아니다. 가짜 SMTP 값으로 우회하지 않는다.
3. SES 계정은 ProductionAccessEnabled=false(샌드박스). 도메인 인증 성공과 일반
   수신자 발송 허가는 별개다. 사용자가 실제 사용 목적/반송·신고 처리 방침을 확인해
   운영 사용 승인을 요청해야 한다. 대신 내용을 지어내 신청하지 않는다.
4. VM OCR 서비스 기동 및 VPN 경로/8100 노출 검증 미완료.
5. 운영 VM identity 발급 확인과 별개로, Flyway 실제 마이그레이션, readiness, OAuth 로그인,
   문서 업로드/다운로드, 메일 발송 검증 후에만 운영 API를 공개한다.
6. 기존 공고 원본 S3는 후속 명시 승인 후 삭제 완료(아래 기록). 이전 SES 정리는 남아 있다.

## 검증

변경한 운영 계정 준비/기존 배포 계약/SES 설정의 focused 검사: 53 passed.
재작성하며 제거한 전체 테스트를 모두 복원한 것은 아니며, 독립 workflow review
완료로 간주하지 않는다. 비밀값·암호문은 문서에 기록하지 않는다.

## 실제 적용 완료 기록

- prod 적용 성공: 44 created / 2 updated / 7 unchanged, 8m53s.
- 적용 후 `pulumi preview --stack prod --expect-no-changes`: 53 unchanged.
- 운영 작업 후 `pulumi preview --stack test --expect-no-changes`: 36 unchanged.
- 운영 Parameter Store: 22개 등록(값을 출력하지 않고 metadata로 확인).
- 새 `mate-prod-postgres` 생성 완료, 비공개/삭제 방지 활성화.
- bootstrap 도구 실제 실행 PASS: SSM 앱 비밀번호 인증, TLS verify-full,
  DDL/DML, 비관리자 권한. 실제 V24 migration이 사용하는 `btree_gist` 확장 생성도
  앱 계정으로 검증했다. 확장과 검증용 객체는 ROLLBACK. Flyway migration 미실행.
- 운영 문서 버킷: 공개 접근 차단 4개 옵션 모두 true.
- SES domain verified=true, DKIM=SUCCESS, MAIL FROM=SUCCESS.
- SES IAM 시뮬레이션: noreply 발신 allowed, 다른 발신 주소 implicitDeny.
  운영 SSM 경로 읽기 allowed, 테스트 SSM 경로 읽기 implicitDeny.
  이는 IAM 시뮬레이션이며 실제 전송/VM 인증을 대신하지 않는다.
- 공통 VPN/인증/Tunnel은 교체하지 않았다. 운영 API 공개는 false를 유지한다.
- 기존 RDS 인스턴스만 targeted destroy 완료: 1 deleted / 48 unchanged, 7m2s.
  최종 스냅샷 `mate-shared-postgres-final`은 available / 100%로 확인됐다.
  기존 DB는 이 스냅샷으로 복원 가능하다. 보존된 스냅샷에는 저장 비용이 발생한다.
- AWS 조회에서 기존 `mate-shared-postgres`는 없고 새 `mate-prod-postgres`만
  available / publiclyAccessible=false / deletionProtection=true로 확인됐다.
- 기존 DB의 subnet group/parameter group/security group 및 옛 VPN DB 규칙은
  남겨뒀다. VPN에 연결된 관리 기록의 의존성을 정리한 뒤 폐기해야 한다.
  shared 출력에 남아 있을 수 있는 기존 DB 주소는 사용하지 않는다.
  운영 DB 주소의 권위 있는 출처는 이제 prod 출력과 prod Parameter Store다.
- public 테스트 Actuator URL의 404는 HAProxy의 의도된 외부 차단이며 내부 readiness
  검증을 대신하지 않는다. 사용자와 함께 확인한 VM/Mac readiness 결과와 구분한다.
- 코드 commit/push/PR 또는 Backend/AI 코드 변경은 수행하지 않았다.
- 기존 shared 관리 상태는 암호문을 유지한 채 접근 제한 임시 디렉터리에 백업했다.
  비밀 평문을 출력하거나 보고서에 기록하지 않았다.
  이 세션의 백업 위치: `/private/tmp/mate-prod-check.lABUspQF/shared-before-cleanup.json`.

### 다음 실행 순서

1. Backend MAT-233에서 SES API 어댑터와 prod 설정 필수 검사/health를 정리한다.
2. 검증한 prod identity와 공개 CA bundle을 배포 이미지에 연결하고 실제 Flyway
   migration과 prod 내부 readiness를 검증한다.
3. OCR의 실행과 내부 인증/네트워크 경로를 검증한다.
4. SES 운영 사용 승인 및 허용 수신자 대상 실제 발송을 확인한다.
5. 이후 운영 API 공개와 관리자 정적 배포, 배포 자동화로 진행한다.
6. 이전 SES·DB 잔여 자원을 정리한다. 보호를 일괄 해제하지 않는다.

### 후속 사용자 승인 및 S3 정리

- 사용자가 기존 운영 DB 및 공고 원본용 S3 삭제를 명시적으로 승인했다.
- 삭제 직전 공고 원본 버킷의 object versions, delete markers, multipart uploads가
  모두 0인지 재확인했다.
- 해당 archive 버킷 하나의 protect만 해제하고, 9개 자원을 정확한 URN으로 지정했다.
- targeted destroy 결과: 9 deleted / 39 unchanged, 9s.
- 삭제한 버킷: `mate-shared-archive-storage-bucket-fba2f6f`.
  비어 있었으므로 손실된 파일은 없다. 버킷 자체는 삭제됐으며 이름 재사용은 보장되지 않는다.
- test/prod 회사 문서 버킷은 삭제 대상에 포함하지 않았다.
- AWS RDS 재조회 결과 실행 중인 인스턴스는 `mate-prod-postgres` 하나(available).
  VM 테스트 PostgreSQL과 기존 DB의 복구 스냅샷은 실행 중인 RDS 인스턴스와 구분한다.

### 사용자 VM 세션에서 운영 인증 확인

- `/etc/mate/prod/identity`는 root:mate-runtime 소유이며 디렉터리 750,
  인증서·개인키·설정 파일은 640이다. 공개 RDS CA bundle은 644로 존재한다.
- 인증서 subject는 `O=Mate, CN=mate-prod-backend`, issuer는
  `O=Mate, CN=Mate Roles Anywhere Root CA`이며 만료는 2026-12-06 UTC다.
- 기존 백엔드 이미지의 signing helper를 UID/GID 10001, 읽기 전용 identity mount로
  실행해 운영 역할의 임시 AWS 자격 증명 발급 성공을 확인했다.
  자격 증명 평문은 출력하지 않고 성공 여부와 만료 시각만 확인했다.
- 저장된 credential-process의 도구 경로와 certificate/private-key/trust-anchor/profile/role
  인자가 검증한 실행과 일치했다.
- 이 결과는 운영 백엔드의 실제 기동, SSM 읽기, 메일 전송 완료를 뜻하지 않는다.
