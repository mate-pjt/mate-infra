# 운영 SES 인프라와 백엔드 인계 계약

## 소유권과 공급 설정

prod 스택은 SES 도메인 identity, configuration set, MAIL FROM과 Cloudflare
DKIM/MX/SPF DNS, 운영 실행 역할의 발송 권한을 선언한다. 리소스 생성 결과로
다음 일반 설정을 `/mate/prod/backend/` 아래에 생성한다.

| 키 | 값의 출처 |
| --- | --- |
| mate.mail.ses.region | prod AWS 리전 |
| mate.mail.ses.configuration-set-name | 생성한 SES Configuration Set 출력 |
| mate.notification-email.from | noreply@ + email:domain |
| mate.company-membership.invitation-mail.from | 동일한 noreply 발신 주소 |

YAML에 이 생성형 키를 다시 적지 않는다. BackendParametersConfig는 중복을 거절한다.
테스트에는 SES 설정을 생성하지 않는다. SMTP host/port는 테스트 SSM에서 관리하고
Mailpit 허용 호스트/포트는 실행 환경에서 별도로 지정한다.

## Backend MAT-233 구현 계약

- 운영에서 SES v2 SendEmail API와 기본 AWS SDK credential chain을 사용한다.
- VM credential_process가 공급하는 Roles Anywhere 임시 자격 증명을 사용한다.
  별도 SMTP 비밀번호나 정적 AWS 키를 생성하지 않는다.
- 전송 시 configuration set 이름을 사용하고 모든 발신 기능은 허용된 발신 주소를 쓴다.
- 현재 권한은 지정 identity/configuration set 리소스의 ses:SendEmail 및
  ses:FromAddress 조건으로 제한한다. 다른 API/발신 주소는 계약 변경이 필요하다.
- prod에서 spring.mail.host/port/username/password 필수 검사와 SMTP health 의존을
  제거한다. dev의 SMTP host/port 필수 검사와 Mailpit 전용 경계는 유지한다.
- 테스트/로컬의 SMTP와 운영의 SES 선택을 명시하고 SMTP로 조용히 fallback하지 않는다.

## 적용 상태와 배포 전 확인

2026-09-23: prod 인프라를 적용했다. SES identity/DKIM/MAIL FROM 인증 모두 성공,
Configuration Set·Cloudflare DNS 5개·발송 IAM 정책·SSM 공급 설정이 생성됐다.
IAM 발송 권한 시뮬레이션은 allowed지만 실제 메일 전송은 하지 않았다.
ProductionAccessEnabled=false(샌드박스), SendingEnabled=true,
일일 한도 200/초당 1이다. 일반 수신자 발송을 위한 AWS 운영 사용 승인은 별도다.
Backend MAT-233 구현이 남아 있어 운영 앱 실행·발송 완료로 간주하지 않는다.

1. mate-admin 로그인과 계정을 확인한다.
2. 기존 shared/prod 상태와 SES·DNS 리소스의 실제 소유권을 비교한다. 기존 RDS 등
   관련 없는 자원 삭제/교체가 포함된 전체 up을 실행하지 않는다.
3. 승인된 계획으로 SES/DNS/IAM/SSM을 적용하고 DNS 인증 성공을 확인한다.
4. 해당 리전의 production access, sending enabled, quota 및 반송/신고 처리 정책을 확인한다.
5. Backend MAT-233 구현과 설정 검증 후 승인된 수신자에 한해 발송을 검증한다.

이 문서는 설정 계약이며 백엔드 코드 구현이나 운영 사용 승인을 대신하지 않는다.
