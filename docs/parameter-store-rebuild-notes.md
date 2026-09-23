# Parameter Store 재작성 설정 정리

> 아래는 2026-09-22 당시 기록이다. 이후 실제 적용 및 확인 결과는
> [2026-09-23 운영 준비 기록](production-readiness-2026-09-23.md)을 우선 참조한다.

2026-09-22 기준. 로컬 코드와 YAML만 수정했다. AWS 적용, 비밀값 복호화,
실제 DB 접속 검증은 수행하지 않았다. `__main__.py`의 실행 차단을 유지한다.

## 설정 출처

- 복원 원본: `work/MAT-232-infra-cicd`의 환경별 Pulumi YAML.
- test: 기존 비밀값 10개와 변경 번호를 같은 스택에 암호문 그대로 복원.
- prod: 기존 DB 앱 계정 비밀번호 1개와 변경 번호를 암호문 그대로 복원.
- 일반값은 기존 설정을 유지하되 아래 변경만 수행.
- 다른 스택으로 암호문을 복사하지 않으며 테스트 인증키를 운영에 재사용하지 않는다.

## 변경한 연결

| 설정 | 처리 |
| --- | --- |
| test DB URL | `jdbc:postgresql://10.60.0.2:15432/mate_test` |
| test SMTP 호스트 | `10.60.0.2`, 기존 포트 1025 유지 |
| test/prod 문서 버킷 | `DocumentStorage.bucket_name` 출력에서 생성 |
| prod DB URL | `Database`의 host/port/database_name 출력에서 생성 |
| prod DB TLS | 기존 `sslmode=verify-full` 및 `/run/rds-ca-bundle.pem` 유지 |

생성형 설정은 YAML에서 제거하고 `with_generated()`로 합친다. 이름이
중복되면 오류를 내므로 YAML 값이 리소스 출력을 조용히 덮어쓸 수 없다.
최종 선언 개수는 test 22개(일반 11 + 생성 1 + 비밀 10),
prod 4개(일반 1 + 생성 2 + 비밀 1)다. 운영 설정이 완성됐다는 뜻은 아니다.

## 남은 확인

- prod에는 OAuth, JWT, 외부 API, 내부 API, OCR, 메일 관련 운영값이
  백업에 없었다. 별도 준비 여부를 확인해야 하며 테스트 값으로 대신하지 않는다.
- test OAuth 콜백은 기존 `api-test.mate-bid.com`, 프론트 origin은
  `https://local.mate-bid.com:3000`을 유지했다. Mac 백엔드로 직접 로그인하려면
  요청 시작점과 콜백 대상이 같은 백엔드를 사용하도록 로컬 설정과 Google 등록을
  별도로 확인해야 한다. 현재 설정을 로컬 백엔드용으로도 완료됐다고 간주하지 않는다.
- test OCR은 기존 VM loopback 주소를 유지했다. Mac에서 사용할 OCR 경로와
  노출 정책은 미확정이다. VPN 포트나 방화벽은 이 작업에서 변경하지 않았다.
- Mac/VM에서 VPN DB·SMTP 주소 접근이 가능한지 실제 연결 검증이 필요하다.
- 복원한 DB 비밀번호와 실제 앱 계정 비밀번호 일치 여부는 미검증이다.
  Parameter Store 값 변경은 PostgreSQL 비밀번호 변경이 아니다.
- RDS 관리자 비밀번호는 AWS 관리 Secrets Manager 비밀값이며,
  `mate_prod_app`의 Parameter Store 비밀번호와 구분한다.
- 기존 shared RDS를 prod 코드로 이동하는 상태 이전은 별도 작업이다.
  새 RDS 생성이나 기존 DB 삭제를 승인한 것이 아니다.
- 암호화 메타데이터와 암호문 일치만 확인했으며 실제 Pulumi 복호화는 미검증이다.
- 일반값으로 비밀 설정을 넣지 못하도록 이름 기반 검사를 복원했다.
  이름만으로 모든 민감값을 판별할 수는 없으므로 공개 전 별도 검토가 필요하다.
- 기능 테스트는 사용자 요청에 따라 보류했다. 전체 재작성 완료 후 수행한다.

## 비밀값 갱신

기존 값 복원에는 기존 `backend:secretParameterVersions` 번호를 유지한다.
새 비밀값으로 변경할 때는 Pulumi의 암호화 설정을 갱신하고 write-only 변경
번호도 올려야 한다. 비밀값이나 암호문을 이 문서에 기록하지 않는다.

## 메일 구성 결정

- 사용자 승인: 발신 도메인 `mate-bid.com`, 기본 발신 주소 `noreply@mate-bid.com`.
- 테스트·로컬은 Mailpit SMTP를 유지하고, 운영은 SES API로 전환한다.
- 운영 SES API는 Roles Anywhere로 얻은 임시 AWS 자격 증명을 사용한다.
  운영용 SMTP 자격 증명을 새로 만들지 않는다.
- 현재 백엔드는 JavaMailSender/SMTP 기반이다. 이 결정만으로 구현이 바뀐 것은 아니다.
  SES 전송 어댑터, 환경별 선택, SMTP 의존 상태 검사, 발송 테스트를 별도 작업으로 진행한다.
- 인프라에는 SES 도메인 인증, DNS 인증 레코드, 제한된 발신 권한을 구성해야 한다.
  SES 운영 사용 승인 여부, 발송 제한, 반송·신고 처리도 실제 발송 전에 확인한다.
- 도메인 인증은 수신용 메일함을 만드는 작업이 아니다. AWS와 Cloudflare에는 아직 적용하지 않았다.

## 운영 메일의 스택 소유권 정리

- SES 발신 신원, Configuration Set, MAIL FROM, DKIM 및 MAIL FROM DNS는
  모두 prod 스택에서 선언한다. shared에서 SES 출력을 읽는 연결은 사용하지 않는다.
- shared에는 네트워크·VPN·CA와 향후 공통 Tunnel용 Cloudflare 설정을 유지한다.
- DNS 함수는 이름을 인자로 받아 `mate-prod-email-*` 이름으로 선언한다.
- prod에는 공개된 도메인·Zone ID·Account ID와 AWS Native 리전·허용 계정을 추가했다.
- shared의 Cloudflare 토큰 암호문을 prod로 복사하거나 복호화하지 않았다.
  실제 적용 전 prod 스택용 암호화 설정 또는 배포 환경의 Cloudflare 인증이 필요하다.
- 운영 IAM 역할에 SES 발송 정책을 연결하는 코드를 작성했다. 전달 변수는
  분기 전에 None으로 선언하고 prod에서만 SES 출력 및 noreply 발신 주소로 채운다.
  test에는 SES 정책을 생성하지 않으며, 운영 Profile은 메일 정책에도 의존한다.
  실제 IAM 권한 적용과 발송 검증은 아직 수행하지 않았다.
- 이 변경은 로컬 코드의 소유권 정리일 뿐, 기존 AWS/Pulumi 상태를 옮긴 것이 아니다.
  shared에 존재할 수 있는 이전 SES 자원과 DNS의 상태 이전·보존·폐기 계획을
  확인하기 전에는 적용하지 않는다. `__main__.py`의 실행 차단을 유지한다.

## 공통 API Tunnel 재작성

- shared에 Edge 컴포넌트와 Tunnel ID·secret 토큰 출력을 연결했다.
- 기존 백업의 리소스 이름·타입·부모 관계를 유지했지만 실제 상태 조회 및
  변경 계획 확인은 아직 하지 않았다. 기존 Tunnel을 새로 생성하거나 적용하지 않았다.
- 테스트 공개 설정은 true, 운영은 false다. 테스트 경로는 VM의
  `http://127.0.0.1:18081`, 운영을 명시적으로 켜는 경우에는 18080을 사용한다.
- 일치하지 않는 요청은 마지막 `http_status:404` 규칙으로 처리한다.
- 활성화한 API만 proxied CNAME으로 Tunnel에 연결한다. 메일 DNS는 별도로 prod에서 관리한다.
- HAProxy 설정, routes.map, VM 파일, 실행 중인 blue/green 선택은 변경하지 않았다.
- 이번에는 코드/설정의 정적 확인만 수행하며 기능 테스트와 실제 연결 검증은 보류한다.

## 프론트 주소 결정 및 추가 연결 과제

- 운영 사용자 프론트: `https://mate-bid.com`, 운영 API: `https://api.mate-bid.com`.
- 테스트 사용자 프론트: `https://dev.mate-bid.com`, 테스트 API: `https://api-test.mate-bid.com`.
- 운영 관리자 배포 주소: `https://admin.mate-bid.com`.
- `admin-test.mate-bid.com`은 사용자 확인에 따라 Mac 전용 로컬 별칭이다.
  공개 Cloudflare DNS나 Tunnel 경로를 생성하지 않는다. hosts 등록, HTTPS 인증서,
  개발 서버 허용 호스트 및 실제 포트는 별도 준비가 필요하다.
- test/prod S3 문서 CORS에 각각 dev/mate-bid 프론트 origin을 추가했다.
  S3 CORS 허용은 버킷 공개, API CORS 허용 또는 프론트 배포를 의미하지 않는다.
- 현재 Backend AuthenticationCorsConfiguration은 frontendOrigin 하나만 허용한다.
  기존 test의 로컬 frontend-origin은 유지했다. dev와 로컬을 함께 사용하려면
  API 허용 origin 목록과 OAuth 완료 후 이동 주소 정책을 분리해 검토해야 한다.
  해당 Backend 변경과 관리자 개발 서버 설정은 이 infra 작업에서 수정하지 않았다.
- admin-test의 프로토콜·포트를 확정하기 전에는 추정 origin을 허용 목록에 넣지 않는다.
