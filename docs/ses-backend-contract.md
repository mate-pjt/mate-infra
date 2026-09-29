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

## Backend 전송 계약

- 운영에서 SES v2 SendEmail API와 기본 AWS SDK credential chain을 사용한다.
- VM credential_process가 공급하는 Roles Anywhere 임시 자격 증명을 사용한다.
  별도 SMTP 비밀번호나 정적 AWS 키를 생성하지 않는다.
- 전송 시 configuration set 이름을 사용하고 모든 발신 기능은 허용된 발신 주소를 쓴다.
- 현재 권한은 지정 identity/configuration set 리소스의 ses:SendEmail 및
  ses:FromAddress 조건으로 제한한다. 다른 API/발신 주소는 계약 변경이 필요하다.
- prod에서 spring.mail.host/port/username/password 필수 검사와 SMTP health 의존을
  제거한다. dev의 SMTP host/port 필수 검사와 Mailpit 전용 경계는 유지한다.
- 테스트/로컬의 SMTP와 운영의 SES 선택을 명시하고 SMTP로 조용히 fallback하지 않는다.

## 운영 알림과 배포 전 확인

### 반송·신고 알림

`email:feedbackEmail`을 prod에 설정하면 기존 SES 도메인의 Bounce/Complaint 알림을
전용 Standard SNS 토픽과 운영 이메일 구독으로 연결한다. SES의 계정·configuration set
수신 억제와 별개로 사람이 알림을 확인하는 경로이며 앱의 자동 재발송을 추가하지 않는다.
토픽 게시 권한은 SES 서비스와 현재 계정의 정확한 identity ARN으로 제한한다.
원본 이메일 헤더는 포함하지 않지만 알림에는 수신 주소 등 운영상 민감한 메타데이터가
있을 수 있으므로 접근이 제한된 팀 메일함만 사용한다.

SNS 확인 메일에서 담당자가 직접 구독을 승인해야 한다. Pulumi 생성 성공이나
`PendingConfirmation`은 알림 수신 완료가 아니다. 토큰/확인 URL을 로그나 채팅으로
전달하지 않는다. 미확인 email 구독은 AWS가 unsubscribe를 허용하지 않을 수 있으므로
파괴·재생성을 복구 수단으로 사용하지 않는다. 기존 email feedback forwarding은 유지한다.

운영 담당자는 반송·신고 알림과 SES 평판을 확인하고, 신고 주소에 대한 추가 발송을
중지하며 원인을 조사한다. 이 운영 절차와 실제 수신 동의 정책을 확인한 뒤 production
access를 신청한다. AWS의 심사 대기와 승인 완료를 구분하고, sandbox 해제만으로
앱의 첫 운영 기동이나 수신함 도착 검증을 완료했다고 판단하지 않는다.

1. mate-admin 로그인과 계정을 확인한다.
2. 기존 shared/prod 상태와 SES·DNS 리소스의 실제 소유권을 비교한다. 기존 RDS 등
   관련 없는 자원 삭제/교체가 포함된 전체 up을 실행하지 않는다.
3. 승인된 계획으로 SES/DNS/IAM/SSM을 적용하고 DNS 인증 성공을 확인한다.
4. 해당 리전의 production access, sending enabled, quota 및 반송/신고 처리 정책을 확인한다.
5. Backend 전송 구현과 설정 검증 후 승인된 수신자에 한해 발송을 검증한다.

이 문서는 설정 계약이며 백엔드 코드 구현이나 운영 사용 승인을 대신하지 않는다.
