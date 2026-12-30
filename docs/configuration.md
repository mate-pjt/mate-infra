# AWS 및 Cloudflare 설정 계약

이 문서는 현재 `__main__.py`와 `mate_infra/config/`, `mate_infra/components/`의
입력과 자원 소유 관계를 설명한다. 운영 적용 여부를 증명하는 문서는 아니다.
`Pulumi.shared.yaml`, `Pulumi.test.yaml`, `Pulumi.prod.yaml`에는 일반 설정과
Pulumi가 생성한 `secure:` 암호문을 저장한다. 평문 비밀값·개인키·복호화 자격증명은
커밋하지 않는다. `secure:` 표시를 직접 붙인다고 값이 암호화되지는 않는다.

## 스택별 자원과 실행 경계

| 스택 | 생성·관리하는 자원 | 다른 스택에서 참조하는 출력 |
| --- | --- | --- |
| shared | VPC, 공개·DB 서브넷과 라우팅, WireGuard EC2·SSM·EIP, Roles Anywhere trust anchor, Cloudflare Tunnel·선택한 API DNS | 없음 |
| test | 비공개 문서 S3, backend SSM, Roles Anywhere 실행 역할·profile | shared trust anchor |
| prod | RDS PostgreSQL, VPN↔DB 보안 그룹 규칙, SES·메일 DNS, 비공개 문서 S3, backend SSM, 실행 역할·profile | shared VPC·DB 서브넷·VPN 보안 그룹·trust anchor |

장기 보관 ArchiveStorage는 현재 생성하지 않는다. test PostgreSQL과 Mailpit은
VM Compose에서 관리한다. prod 문서 S3는 prod 스택이 직접 생성한다.
이전 `identity:enabled`, `email:enabled`, `edge:enabled`, `runtime:enabled` 플래그와
`email:address`, `runtime:senderAddress`는 현재 입력 계약이 아니다.

허용 스택은 `shared`, `test`, `prod`다. shared/prod는 preview를 허용하지만 실제 적용에는
실행 환경의 `MATE_INFRA_APPROVED_APPLY`가 대상 스택 이름과 일치해야 한다.
이 값은 검토를 대신하지 않는다. test에는 같은 적용 차단 조건이 없다.
`pulumi up`은 VM 설치·Backend 배포·DB 사용자 역할 초기화를 수행하지 않는다.

설정은 실행 순서에 따라 읽는다. shared는 network·vpn·identity·edge 설정을 읽고
VPN과 VPC의 주소 중복을 검사한 뒤 자원을 등록한다. test는 문서 origin부터,
prod는 database 설정부터 읽는다. prod에는 빈 설정으로 아무 자원도 만들지 않는
비활성 모드가 없다. 이후 필수 설정이 빠졌을 때 앞선 자원 등록까지 없었다고
가정하면 안 된다.

## shared 설정

| 네임스페이스 | 필수 키 |
| --- | --- |
| aws | `region` |
| network | `vpcCidr`, `availabilityZones`, `publicSubnetCidr`, `databaseSubnetCidrs` |
| vpn | `instanceType`, `amiId`, `wireguardCidr`, `serverAddress`, `listenPort`, `peers`, 비밀값 `serverPrivateKey` |
| identity | `caCertificatePath` |
| edge | `accountId`, `zoneId`, `domain` |

vpn의 `wireguardCidr`, `serverAddress`, `listenPort`, `peers`, `serverPrivateKey`는 서버를 처음 만들 때만
쓴다. 바꿔서 적용해도 이미 있는 VPN 서버에는 반영되지 않으므로 [runbook](runbook.md)의
"VPN을 통한 VM 관리 접속" 절차를 따른다. 특히 `listenPort`만 바꾸면 보안 그룹만 바뀌어 VPN이 모두 끊긴다.

AZ는 두 개 이상이며 중복되면 안 된다. DB 서브넷 수는 AZ 수와 같아야 한다.
VPC와 서브넷은 IPv4 /16–/28 범위이고, 서브넷은 VPC 내부에서 서로 겹치면 안 된다.
VPN 대역은 VPC와 겹치면 안 된다. 피어는 `name`, `/32` 형식의 `address`,
32바이트 Base64 `publicKey`를 지정한다. 피어 이름·주소·공개키는 고유해야 한다.
서버 주소는 VPN 접두사 또는 /32를 허용하며 예약 주소는 사용할 수 없다.
AMI와 인스턴스 아키텍처의 실제 호환성은 별도 확인 대상이다.

`identity:caCertificatePath`는 실행 디렉터리 기준 공개 CA 인증서 경로다.
로더는 ASCII 공개 인증서 한 장만 읽으며 개인키 혼입·다중 인증서를 거부한다.
X.509 v3 CA와 인증서 서명 용도, 자체 서명, RSA 2048비트 이상 또는 EC 256비트 이상,
SHA-256/384/512 서명, 현재 유효하며 잔여 기간이 30일을 초과하는지 검증한다.
공개 인증서는 Pulumi 암호문의 복호화 키가 아니다. CA 개인키와 VM 인증서 발급·설치는
별도 운영 절차다.

VPN 서버 키는 SSM SecureString의 write-only 입력으로 전달되고 EC2 역할은 해당 경로만
읽는다. 현재 변경 번호는 코드에 1로 고정되어 있으므로 키 교체에는 별도 변경이 필요하다.
config는 서버 개인키의 Base64 형식과 디코딩 결과 32바이트를 검증한다.
Pulumi secret Output은 값이 결정될 때 검증하고 비밀 표시를 유지한다.
SSM 리소스의 `allowed_pattern`도 형식 조건을 지정한다.

`edge:publishTestApi`, `edge:publishProdApi`는 선택 설정이며 기본 false다.
둘 다 false면 API DNS를 생성하지 않고 Tunnel은 404를 반환한다. 공개한 prod API는
VM loopback 18080, test API는 18081로 전달한다. Tunnel token 출력은 Pulumi secret이다.
토큰 파일을 VM에 전달하고 권한을 설정하는 작업은 별도다.

### 팀 전용 Mailpit

`edge:mailpitAccess`가 없으면 Mailpit DNS, Access, ingress를 만들지 않는다.
설정할 때는 `teamName`(Access 조직의 bare slug), `identityProviderId`(기존
One-time PIN UUID), `allowedEmails`(소문자 exact 이메일 목록)가 모두 필요하다.
`sessionDuration`은 선택 값이며 기본 `24h`, 허용 값은 `30m`, `1h`, `8h`, `24h`다.

shared `Edge`는 이메일 allowlist 정책, OTP 전용 Access 앱, 프록시 DNS,
`mailpit.<edge:domain>` → `http://127.0.0.1:8025` ingress를 관리한다.
Mailpit ingress에만 Access JWT audience/issuer 검증을 설정한다. 기존 API는
이 인증 정책의 영향을 받지 않으며 SMTP 1025는 공개하지 않는다.

이미 대시보드에서 만든 Access 앱/정책은 **먼저 기존 자원을 import**해야 한다.
새 Access 앱을 중복 생성하거나 공개 경로를 먼저 추가하지 않는다.
이메일 허용은 메일함 전체 접근 권한이며, 해당 수신자의 메일만 격리하는 기능이 아니다.
자세한 권한·가져오기·검증 순서는 [Mailpit runbook](mailpit-access.md)을 따른다.

## prod 데이터베이스·메일 설정

`database` 필수 키는 `databaseName`, `engineVersion`, `instanceClass`,
`allocatedStorage`, `maxAllocatedStorage`, `backupRetentionDays`, `multiAz`,
`deletionProtection`이다. PostgreSQL 16.x, 최소 20GiB, 초기 용량 이상의 확장 상한,
1–35일 백업 보존을 요구한다. DB 이름은 기존 계약대로 1–63자의 ASCII 영문·숫자·밑줄이며
첫 글자는 영문 또는 밑줄이어야 한다.

`network:sharedStack`에서 `vpcId`, `databaseSubnetIds`, `vpnSecurityGroupId`를 참조한다.
RDS는 비공개·암호화·TLS 강제·관리형 관리자 비밀번호를 사용한다. VPN 보안 그룹에서
DB 보안 그룹으로 향하는 TCP 5432 송신·수신 규칙도 prod가 관리한다.

메일에는 `email:domain`과 `edge:accountId`, `edge:zoneId`, `edge:domain`이 필요하다.
두 도메인은 일치해야 한다. prod는 AWS Native SES 도메인 identity, TLS 필수
configuration set, `mail.<domain>` MAIL FROM 및 MX·SPF·DKIM DNS를 생성한다.
Cloudflare DNS를 관리하는 shared와 prod는 각각 provider 인증을 준비해야 한다.
메일 DNS는 프록시하지 않는다. MAIL FROM MX 실패 정책은 `REJECT_MESSAGE`다.

prod 역할은 해당 SES identity·configuration set과 `noreply@<domain>` 발신 주소에만
`ses:SendEmail` 권한을 갖는다. SMTP 자격증명은 생성하지 않는다.

## test·prod 문서 저장소와 실행 역할

두 환경 모두 `storage:documentAllowedOrigins`, `runtime:sharedStack`,
`runtime:sessionSeconds`가 필수다. 세션은 900–3600초다. shared 출력의 trust anchor를
사용하며 인증서 CN은 `mate-<stack>-backend`, 조직은 `Mate`로 제한한다.
각 역할은 자기 환경 backend SSM 경로와 문서 S3의
`quarantine/company-documents/*`, `managed/company-documents/*`에만 접근한다.
문서 객체 업로드·읽기·삭제·버전 관리 및 해당 접두사의 목록 조회를 허용한다.

문서 버킷은 공개 접근 차단, 소유권 강제, AES256 암호화, 버전 관리, TLS 강제 정책을
사용한다. CORS는 PUT·GET·HEAD를 허용한다. 진입점은 origin을 비어 있지 않은 문자열 목록으로 검사한다.
컴포넌트는 자원을 등록하기 전에 exact HTTP(S) origin을 검증하며 wildcard, 경로,
사용자 정보, query, fragment, 공백 및 잘못된 포트를 거부한다. 이는 백엔드 API CORS와 별개다.

## 환경별 SSM과 비밀값

`backend:plainParameters`는 Spring 속성 이름과 문자열 mapping이며 생략 시 빈 목록이다.
`backend:secretParameterVersions`는 비밀 속성 이름과 양의 정수 변경 번호 mapping이다.
각 비밀값은 같은 `backend:<속성이름>`의 Pulumi secret으로 제공한다. 비밀값을 명령행
인수에 적지 않고 `pulumi config set --stack test --secret backend:spring.datasource.password`
같은 명령의 대화형 입력을 사용한다. 비밀값 변경 시 변경 번호도 증가시킨다.
번호는 SSM `value_wo_version`이며 SSM 자체 버전과는 다르다.

일반값은 String, 비밀값은 SecureString write-only로 `/mate/<stack>/backend/` 아래에
게시한다. 민감한 속성 이름을 일반값으로 지정하거나 이름이 중복되면 거부한다.
점·하이픈 변환 후 Pulumi 논리 이름이 충돌하는 경우도 거부한다.

다음 값은 자원 출력에서 생성하므로 YAML 일반 설정과 중복 선언할 수 없다.

| 환경 | 생성 설정 |
| --- | --- |
| test·prod | `mate.company-document.storage.bucket` |
| prod | `spring.datasource.url`, `mate.mail.ses.region`, `mate.mail.ses.configuration-set-name`, `mate.notification-email.from`, `mate.company-membership.invitation-mail.from` |

prod JDBC URL은 `mate-service` 안의 운영 DB(`localhost:25432/mate_prod`)를 가리키고 `sslmode=verify-full` 및
`sslrootcert=/run/rds-ca-bundle.pem`을 쓴다. 이 파일에는 서버 DB의 CA(`/etc/mate/prod/postgres/ca.crt`)도 들어 있어야 한다. 앱 사용자와 비밀번호는 별도 입력이다.
SSM 비밀번호 변경만으로 DB 사용자 비밀번호가 바뀌지는 않는다. 마이그레이션 계정의
암호는 앱 SSM 경로에 게시하지 않는다. 테스트 DB와 Mailpit의 주소는 VM 네트워크에 맞춘다.

## 검증 범위

테스트는 합성 설정과 Pulumi mock으로 리소스 입력, 권한, TLS 연결 문자열, stack 소유 관계와
입력 거부 계약을 검증한다. 실제 stack 파일 복호화, AWS·Cloudflare·운영 DB 접속이나
현재 운영 상태를 검증하지 않는다. 복원된 거부 테스트는 DB 이름·VPN 키·CA·문서 origin의 안전 계약을 유지한다.
격리 Docker 검사는 prod 앱의 Flyway DDL 허용과 비관리자·역할 생성 금지 경계를 검증한다.

VPN user-data의 AWS CLI 2.36.40 설치기는 저장소의 서명 공개키와 fingerprint 및
서명을 검증한 후 압축 해제한다. 테스트는 명령 대역과 Bash 문법 검사만 실행하며
실제 CLI 다운로드·설치를 하지 않는다.
VM 절차는 [runbook](runbook.md)과 [Backend 배포](backend-deployment.md)를 따른다.
