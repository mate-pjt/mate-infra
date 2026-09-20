# AWS 및 Cloudflare 설정 계약

실제 배포 입력인 `Pulumi.shared.yaml`, `Pulumi.test.yaml`, `Pulumi.prod.yaml`을
Git으로 관리한다. 일반 설정과 Pulumi가 생성한 `secure:` 암호문을 함께 저장하며,
평문 비밀값·개인키·복호화 자격 증명은 커밋하지 않는다.
로컬과 CI/CD는 같은 설정을 사용하되 인증 권한은 별도로 준비해야 한다.
설정 파일을 커밋하는 것만으로 AWS 적용이나 배포 자동화가 이루어지는 것은 아니다.

## 설정 변경과 비밀값 관리

저장소 루트에서 대상 스택을 명시해 명령을 실행한다. 비밀값은 명령행 인수에 적지 않고
`pulumi config set --stack test --secret backend:spring.datasource.password`의
대화형 입력으로 등록한다. Pulumi가 암호화한 결과를 YAML에 저장하며, `secure:`만
직접 붙인다고 평문이 암호화되지는 않는다. Git은 저장된 내용을 그대로 기록한다.

로컬 AWS 작업은 `AWS_PROFILE=mate-admin pulumi preview --stack test --diff`처럼
프로필을 명시하고 변경 대상을 확인한다. shared/prod도 해당 스택 이름으로 확인하며,
실제 적용은 preview 검토와 승인 후 수행한다. 암호문을 읽으려면 AWS 인증과 별개로
해당 Pulumi 스택의 복호화 권한도 필요하다. 비밀값을 출력하는 명령은 로그에 남기지 않는다.

## 미설정 상태와 배포 경계

- shared: network, database, vpn, storage 필수 설정을 먼저 읽고 검증한다.
  기본 stack의 `aws:region`만으로는 network 설정 오류로 중단하며 리소스를 등록하지 않는다.
- test: `storage:documentAllowedOrigins`가 필수다. 누락 시 SSM 컴포넌트 등록 전 중단한다.
  설정하면 문서 S3는 생성 대상이다. 별도의 storage enabled 플래그는 없다.
- prod: 파라미터 설정을 생략하면 빈 목록이다. 파라미터도 없고 runtime도 비활성화한
  경우 AWS 리소스가 없다. 현재 실제 설정에는 DB 파라미터와 runtime 활성화가 포함된다.
- `identity:enabled`, `email:enabled`, `edge:enabled`, `runtime:enabled`는 기본 false다.
  활성화할 때 각각 아래 필수값이 필요하다.
- shared의 필수 설정을 모두 채우면 VPC, RDS, VPN, 장기 보관 S3는 생성 대상이다.
  별도 전체 AWS enabled 플래그는 없다. preview의 생성·교체·삭제 목록을 반드시 검토한다.

실제 클라우드 검증과 적용은 별도 승인 작업이다. `pulumi up`은 VM 설치, Backend 배포,
데이터베이스 역할 생성은 수행하지 않는다. 다만 AWS 리소스·SSM·Tunnel 변경은
기존 서비스에 영향을 줄 수 있으므로 적용 범위를 검토해야 한다.

## shared 필수값

전체 키와 자료형은 `Pulumi.shared.yaml`과 `mate_infra/config/`를 참고한다. AZ 두 개 이상과 서로 겹치지 않는
VPC 내부 서브넷, VPC와 겹치지 않는 VPN 대역이 필요하다. AMI는 해당 리전의 Ubuntu
24.04 이미지와 선택한 EC2 아키텍처가 일치해야 한다. RDS 버전을 변경할 때는 현재
리전의 제공 여부와 업그레이드 경로를 확인한다. RDS는 비공개이며 운영용이다.
테스트 PostgreSQL 및 Mailpit은 기존 VM Compose로 관리한다.

`vpn:peers`에는 이름, /32 주소, 장치의 공개키를 지정한다. 서버 개인키는 파일이나
명령행 인수에 평문을 남기지 않고 `pulumi config set --stack shared --secret vpn:serverPrivateKey`
대화형 입력으로 별도 설정한다. 이 키는 SSM SecureString write-only 값으로 전달되고
EC2가 자신의 키 경로만 읽는다. 현재 서버 키 버전은 코드에서 1로 고정되어 있어
키 교체 시 버전 증가와 클라이언트 변경 절차를 별도 설계해야 한다.

shared 장기 보관 S3는 `public/*`에 공개 읽기를 허용하고 GLACIER_IR 업로드를 요구한다.
민감 문서를 저장하지 않는다. test 문서 S3는 공개 접근 차단, 버전 관리, 암호화 및 TLS
정책을 사용하며 `quarantine/company-documents/*`, `managed/company-documents/*`로
실행 역할의 접근 범위를 제한한다. 운영 문서 S3는 이 코드에서 생성하지 않는다.

## 선택적 설정

| 기능 | 활성화 시 필수 설정 | 추가 설정 |
| --- | --- | --- |
| Roles Anywhere CA | `identity:caCertificatePath` (저장소의 공개 CA 인증서 상대 경로) | 유효한 자체 서명 CA, 잔여 유효기간 30일 초과 |
| SES | `email:domain` 또는 `email:address` 중 하나 | 주소 모드는 소유자 인증 필요 |
| Cloudflare Tunnel | `edge:accountId`, `edge:zoneId`, `edge:domain`, provider 인증 | `edge:publishTestApi`, `edge:publishProdApi` 기본 false |
| 환경 실행 역할 | `runtime:sharedStack` = `<organization>/mate-infra/shared` | `runtime:sessionSeconds` 900–3600, 선택적 `runtime:senderAddress` |

Cloudflare provider 인증은 shared의 `cloudflare:apiToken` 암호화 설정으로 관리한다.
두 API 공개 플래그가 false면 Tunnel은 모든 요청에 404를 반환하고 API DNS를 만들지 않는다.
공개 시 prod는 VM loopback 18080, test는 18081 HAProxy로 연결한다.
SES 도메인 모드와 edge를 함께 켜면 도메인이 일치해야 DNS 레코드를 자동 생성한다.
Tunnel token 출력은 Pulumi secret이며 로그나 문서에 복사하지 않는다.
VM의 token 파일 전달·권한 설정은 별도 운영 절차다.

runtime 활성화 전 shared에 trust anchor 출력이 있어야 한다. test는 자신의 문서 S3,
prod는 shared archive S3 권한을 사용한다. sender를 지정하면 shared SES 출력도 필요하다.
CA 개인키 및 VM 인증서 발급·설치는 이 작업에 포함하지 않는다.

CA 공개 인증서는 `certificates/mate-root-ca.crt.pem`을 사용한다. 로컬과 CI에서 같은
파일을 읽도록 저장소 루트 기준 상대 경로를 설정한다. `.gitignore`는 이 파일만 예외로
허용한다. CA/VM 개인키는 포함하지 않는다. 이 공개 인증서는 Roles Anywhere 신뢰
등록용이며 Pulumi 암호문의 복호화 키가 아니다.

## 환경별 SSM

`backend:plainParameters`는 Spring 속성 이름과 문자열의 mapping이다.
`backend:secretParameterVersions`는 비밀 속성 이름과 양의 버전 번호의 mapping이다.
각 비밀값은 `pulumi config set --stack test --secret backend:spring.datasource.password` 같은
대화형 입력으로 제공하고 값 변경 시 버전을 증가시킨다. secret은 SecureString의
write-only 입력을 사용한다. 평문 속성으로 암호·토큰을 지정하면 검증에 실패한다.

변경 번호는 `value_wo_version`으로 전달하며 SSM 자체 버전 번호와는 별개다.
Parameter Store의 DB 비밀번호를 바꾸는 것만으로 DB 사용자 비밀번호가 변경되지는 않는다.

prod는 app 역할 및 verify-full TLS 연결을 사용한다. 공개 RDS CA 파일을 실행 환경에
준비해야 한다. test는 VM PostgreSQL과 Mailpit을 가리킨다. `127.0.0.1`은 백엔드의
실행 네트워크 기준이므로 Mac에서 VM 서비스를 사용하려면 VPN 목적지 등 로컬 실행
설정을 맞춰야 한다. 테스트 문서 S3의 CORS 설정은 백엔드 API CORS와 별개다.

prod의 `databaseBootstrap:migratorPassword`는 과거 DB 초기화 도구가 저장한
마이그레이션 계정의 암호화 비밀번호다. 현재 Pulumi 코드에서는 소비하지 않지만
복구·운영용으로 보존하며 백엔드 SSM 경로에 게시하지 않는다. 현재 DB와의 일치 여부는
별도 접속 검증 대상이다. test에는 shared 전용 장기 보관 S3 설정을 중복 저장하지 않는다.

`tests/test_backend_parameters.py`는 실제 `Pulumi.prod.yaml`을 읽고 AWS 호출과
비밀값을 mock으로 대체하여 앱 계정·TLS·SSM 게시 경계를 검증한다. 실제 복호화나
운영 DB 접속 검증을 대신하지 않는다.
VM 절차는 [runbook](runbook.md)과 [Backend 배포](backend-deployment.md)를 따른다.

## VPN AWS CLI 배포본

VPN user-data는 `install_aws_cli.sh`와 포함된 AWS 배포 서명 공개키를 사용한다.
개인 키가 아니며 CLI 2.36.40과 서명 fingerprint를 코드에 고정한다. HTTPS 다운로드 후
fingerprint와 detached signature 검증을 모두 통과해야 압축 해제·설치를 진행한다.
키의 기준 출처는 AWS CLI 설치 문서의 배포 서명 공개키다. 갱신 시 공식 배포 문서와
fingerprint를 대조하고 key 파일 및 installer를 함께 리뷰한다. 네트워크 설치 검증은
별도 격리 환경에서 수행하며 이 구현 작업에서는 다운로드·설치를 실행하지 않는다.
