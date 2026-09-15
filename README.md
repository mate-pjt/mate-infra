# Mate Infrastructure

Mate 서비스의 인프라를 Python과 Pulumi로 관리하는 저장소입니다.

## Scope

- AWS 네트워크와 비공개 RDS
- Proxmox 환경에서 AWS로 연결하는 VPN 게이트웨이
- 환경별 Parameter Store와 스토리지
- Amazon SES 이메일 발송 기반
- Cloudflare API Tunnel 및 명시적으로 활성화한 DNS

## Deployment boundaries

물리적으로 공유하는 기반과 애플리케이션 환경을 분리합니다.

```text
shared
├── VPC와 네트워크
├── VPN EC2
├── RDS PostgreSQL 인스턴스
└── SES 공통 인증

test
├── 테스트 데이터베이스와 Mailpit은 VM에서 별도 관리
├── /mate/test 파라미터
└── 비공개 문서 S3 (버전 관리, 명시적 CORS)

prod
├── 운영 데이터베이스는 shared RDS 사용, SQL 역할은 별도 관리
├── /mate/prod 파라미터
└── 선택적 Roles Anywhere 실행 역할
```

## Principles

- 실제 인프라 변경 전에 `pulumi preview` 결과를 검토합니다.
- 비용이나 외부 상태를 변경하는 `pulumi up`은 명시적인 승인 후 실행합니다.
- 비밀번호, API 토큰, 비밀키와 평문 설정값은 Git에 저장하지 않습니다.
- 테스트 자격증명은 운영 자원에 접근할 수 없도록 분리합니다.
- 운영 데이터와 장기 보관 대상에는 삭제 방지와 복구 정책을 적용합니다.

## Current status

AWS 기반과 Cloudflare Tunnel 코드가 포함되어 있습니다. 실제 계정의 배포 상태는
이 저장소의 코드만으로 판단하지 않습니다. 실제 stack 설정은 이 변경에 포함하지 않습니다.
[설정 계약과 예시](docs/configuration.md)를 먼저 확인하세요.
R2 및 Pages 자동 구축은 포함하지 않습니다. shared의 장기 보관 S3와 test의 문서 S3는
서로 다른 접근 정책을 사용합니다.

## Backend VM 배포

[Backend 배포 절차](docs/backend-deployment.md)와 [VM 초기화](docs/runbook.md)를 따릅니다.
Backend는 Java로 직접 실행되며 Spring이 Parameter Store를 직접 읽습니다.
관련 Backend 연동 이슈는 완료된 MAT-216이며, 직접 연동을 검증한 jar만 배포합니다.
Python 설정 변환기는 사용하지 않습니다. `pulumi up`은 VM 설치·배포를 실행하지 않습니다.
