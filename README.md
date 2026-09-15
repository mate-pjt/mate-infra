# Mate Infrastructure

Mate 서비스의 인프라를 Python과 Pulumi로 관리하는 저장소입니다.

## Scope

- AWS 네트워크와 비공개 RDS
- Proxmox 환경에서 AWS로 연결하는 VPN 게이트웨이
- 환경별 Parameter Store와 스토리지
- Amazon SES 이메일 발송 기반
- Cloudflare DNS, Tunnel, R2 및 정적 배포 관련 인프라

## Deployment boundaries

물리적으로 공유하는 기반과 애플리케이션 환경을 분리합니다.

```text
shared
├── VPC와 네트워크
├── VPN EC2
├── RDS PostgreSQL 인스턴스
└── SES 공통 인증

test
├── 테스트 데이터베이스와 사용자
├── /mate/test 파라미터
└── 테스트 스토리지

prod
├── 운영 데이터베이스와 사용자
├── /mate/prod 파라미터
└── 운영 스토리지
```

## Principles

- 실제 인프라 변경 전에 `pulumi preview` 결과를 검토합니다.
- 비용이나 외부 상태를 변경하는 `pulumi up`은 명시적인 승인 후 실행합니다.
- 비밀번호, API 토큰, 비밀키와 평문 설정값은 Git에 저장하지 않습니다.
- 테스트 자격증명은 운영 자원에 접근할 수 없도록 분리합니다.
- 운영 데이터와 장기 보관 대상에는 삭제 방지와 복구 정책을 적용합니다.

## Current status

Pulumi 프로젝트의 초기 구조를 구성하는 단계입니다. 아직 이 프로젝트로 생성한 AWS 자원은 없습니다.

## Backend VM 배포

[Backend 배포 절차](docs/backend-deployment.md)와 [VM 초기화](docs/runbook.md)를 따릅니다.
Backend는 Java로 직접 실행되며 Spring이 Parameter Store를 직접 읽습니다.
관련 Backend 연동 이슈는 완료된 MAT-216이며, 직접 연동을 검증한 jar만 배포합니다.
Python 설정 변환기는 사용하지 않습니다. `pulumi up`은 VM 설치·배포를 실행하지 않습니다.
