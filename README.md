# Mate Infrastructure

Mate 서비스의 공통 인프라를 Pulumi로 관리하는 저장소입니다.

## Scope

- AWS: 네트워크, RDS, VPN 게이트웨이, S3 Glacier, Parameter Store, SES, IAM 역할
- Cloudflare: DNS, Tunnel, R2, Pages 관련 인프라
- 로컬 Proxmox 환경과 연결되는 인프라 설정

## Principles

- 인프라 변경은 Pulumi 코드와 검토 가능한 preview를 통해 수행합니다.
- 비밀번호, API 토큰, 비밀키, 평문 설정값은 Git에 저장하지 않습니다.
- 개발과 운영 환경은 Pulumi stack으로 분리합니다.
- 실제 리소스 생성 전 `pulumi preview` 결과를 확인합니다.

Pulumi 프로젝트 구조와 상태 저장소 연결은 다음 단계에서 함께 구성합니다.
