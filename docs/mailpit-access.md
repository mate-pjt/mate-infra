# 팀 전용 Mailpit 도메인

이 문서는 구성/검증 절차이며 실제 적용·검증 범위는 마지막 작업 기록에 구분한다.
MAT-248은 기존 Cloudflare Tunnel을 재사용한다. MAT-247의 EC2 HTTPS 전환은 별개다.

## 범위와 접근 경계

- 공개 URL: `https://mailpit.mate-bid.com`.
- 허용 로그인 이메일: `team.matespace@gmail.com`, 인증 방식: 기존 One-time PIN.
- Access 앱은 호스트 전체를 보호한다. 웹 UI뿐 아니라 `/api/`와 WebSocket도 포함한다.
- OTP를 policy `includes`에 넣으면 OR 조건으로 이메일 제한을 우회할 수 있다.
  이메일은 `includes.email`, 인증 방식은 `requires.login_method`로 결합한다.
- cloudflared가 Mailpit ingress에서만 Access JWT를 추가 검증한다.
- VM의 기존 `127.0.0.1:8025`로 연결한다. cloudflared는 host network를 사용한다.
- SMTP 1025, VM 방화벽/Compose, EC2/VPN, 기존 API 경로는 변경하지 않는다.
- 기존 VPN Mailpit 경로는 유지된다. Access 정책은 인터넷 도메인 경로에 대한 보호다.
- 허용 사용자는 **공유 테스트 메일함 전체**를 볼 수 있다. 수신자별 격리는 아니다.
  테스트 계정/합성 데이터만 사용하고 실제 운영 메일은 저장하지 않는다.

## 필요한 Cloudflare API 권한

기존 DNS/Tunnel 권한을 유지하면서 대상 계정에 아래 권한이 필요하다.

- `Access: Apps and Policies` — Edit (API 문서의 Write).
- `Access: Organizations, Identity Providers, and Groups` — Read.

조직이나 로그인 공급자를 새로 만들지 않으므로 그 범주의 Write는 필요하지 않다.
토큰 평문은 로그/채팅/Git/명령행 인수에 넣지 않는다. 새 토큰을 사용한다면
`pulumi config set --stack shared --secret cloudflare:apiToken`의 대화형 입력으로
저장한다. 기존 토큰 권한 편집이라면 재발급 여부를 확인한다.

## 기존 Access 자원을 가져오는 순서

1. 같은 계정/zone인지 확인한다. Access 앱의 domain/destinations가 정확히
   `mailpit.mate-bid.com` 하나이고 policy가 `Mailpit Team Only`인지 확인한다.
   허용 이메일, 인증 방식, 다른 앱과 정책 공유 여부도 확인한다. 목록이 비어 있어도
   자원 없음으로 단정하지 말고 권한을 확인한다. 403이면 공개/적용을 중단한다.
2. 계정의 조직 `auth_domain`에서 `.cloudflareaccess.com`을 제거한 team slug와
   `type=onetimepin`인 기존 identity provider UUID를 조회한다. 앱 UUID와 정책 UUID는
   서로 다르다. 자격 증명/IdP client secret을 출력하지 않는다.
3. `edge:mailpitAccess`에 위 실측 값과 allowlist를 설정한다. 아래 형식은 예시이며
   team/UUID를 그대로 적용하지 않는다.

   ```yaml
   edge:mailpitAccess:
     teamName: verified-team-slug
     identityProviderId: 11111111-2222-4333-8444-555555555555
     allowedEmails:
       - team.matespace@gmail.com
     sessionDuration: 24h
   ```

4. 기존 두 자원을 **같은 shared Edge 부모 아래** import한다. 실제 ID와 기존
   Cloudflare provider URN을 확인해서 사용한다. import는 state에 기존 자원을 편입하는
   작업이므로 별도 preview를 검토한다. `--generate-code=false`로 코드 생성을 끄고
   기본 삭제 보호는 유지한다.

   - 부모 URN:
     `urn:pulumi:shared::mate-infra::mate:components:Edge::mate-shared-edge`
   - CLI 부모 형식: `--parent 'edge=<위 URN>'`.
   - 정책 type: `cloudflare:index/zeroTrustAccessPolicy:ZeroTrustAccessPolicy`.
   - 정책 논리 이름: `mate-shared-edge-mailpit-policy`.
   - 정책 import ID: `<account-id>/<policy-id>`.
   - 앱 type: `cloudflare:index/zeroTrustAccessApplication:ZeroTrustAccessApplication`.
   - 앱 논리 이름: `mate-shared-edge-mailpit-access`.
   - 앱 import ID: `accounts/<account-id>/<application-id>`.

5. 앱/정책 두 개가 모두 import된 후에만 전체 shared preview를 검토한다.
   기존 API/Tunnel ID가 유지되고 Mailpit 보호 정책, 전용 DNS, 전용 ingress 외의
   변경이 없는지 확인한다. EC2 교체나 다른 AWS 변경이 섞이면 그대로 적용하지 않는다.
6. 검토된 범위만 적용한다. 코드상 policy → app → JWT 보호가 있는 Tunnel config →
   Mailpit DNS 순서로 의존성이 이어진다. 앱과 정책은 `protect=True`다.
   다른 변경이 함께 계획되면 위 두 Access 자원, 기존 `mate-shared-edge-tunnel-config`,
   새 `mate-shared-edge-mailpit` DNS의 정확한 URN 네 개로 `--target`을 제한한다.
   이 제한 preview에서 별도 저장한 plan과 동일한 target 목록을 `up`에도 사용한다.
   새 DNS는 아직 state에 없으므로 최초 target preview에 `--refresh`를 함께 주면
   실패할 수 있다. 이때 기존 세 자원만 먼저 refresh하고 네 자원을 preview한다.
   target 적용은 전체 stack의 다른 변경까지 검증/해결했다는 의미가 아니다.

## 검증

- DNS가 기존 Tunnel을 가리키며 프록시가 켜져 있는지 확인한다.
- 비인증 요청으로 `/`, `/api/v1/messages`가 메일 내용/JSON을 반환하지 않고
  Access 로그인으로 이동하거나 차단되는지 확인한다. `curl`에 `-L`을 주어 실제
  메일 내용을 자동 출력하지 않는다.
- Tunnel의 Mailpit 경로만 `access.required=true`, 정확한 team/audience가 있는지
  확인한다. catch-all 404와 기존 API 경로는 유지되어야 한다.
- 사용자가 허용 이메일 OTP로 로그인하여 웹 화면과 실시간 갱신을 확인한다.
  OTP 및 인증 쿠키는 채팅이나 테스트 로그로 전달하지 않는다.
- allowlist 밖 이메일은 접근 불가인지 별도로 확인한다. 테스트 메일 수신 자체와
  브라우저 인증은 다른 기능이다.
- 기존 공개 API와 VPN Mailpit 경로가 유지되는지 확인한다. 공개 API의 actuator는
  의도적으로 차단돼 있으므로 공개 readiness 404를 장애로 판정하지 않는다.
  readiness가 필요하면 기존 VM 내부 점검 경로를 사용한다.
- 적용 후 preview로 예기치 않은 변경이 남지 않았는지 확인한다.

## 되돌리기

문제가 있으면 Mailpit DNS/공개 ingress만 제거하거나 비활성화한다. 기존 API Tunnel,
Access 보호 앱/정책, VM Mailpit 데이터는 삭제하지 않는다. `edge:mailpitAccess`를
단순 삭제하면 보호된 자원 삭제도 계획되므로 무작정 `up`하지 말고 변경 계획을 검토한다.

## 작업 기록

2026-09-30 KST:

- 사용자가 기존 토큰에 필요한 Access 권한을 추가하고 허용 이메일을
  `team.matespace@gmail.com`으로 수정했다. API 재조회로 둘 다 확인했다.
- 기존 앱·정책을 shared Edge 아래 import했다. shared update #18은 import만 수행했고,
  #19는 사용자의 이메일 수정을 포함한 실제 상태를 refresh했다.
- 전체 preview에서 범위 밖 AWS 자원 삭제 9개와 교체 2개가 발견되어 **전체 적용은
  수행하지 않았다**. 별도 검토 전 전체 `pulumi up`을 실행하지 않는다.
- [shared update #20](https://app.pulumi.com/shoon95/mate-infra/shared/updates/20)은
  위 네 Cloudflare 자원만 target 및 저장 plan으로 제한했다. DNS 1개 생성,
  정책·앱·Tunnel config 3개 수정, 38개 unchanged. AWS 자원이나 VM은 변경하지 않았다.
- API 재조회: 앱 ID/AUD/전체 hostname 유지, exact email + OTP Require, 세션 24h,
  WARP 로그인 비활성화, 앱 정책 1개만 연결됨. Mailpit ingress에만 올바른
  team/AUD와 `required=true`가 있고 기존 test API ingress/catch-all은 유지됐다.
- 비인증 HTTPS `/`와 `/api/v1/messages` 모두 Access 로그인으로 302.
  응답 본문/메일 내용/쿠키는 수집하지 않았다.
- 기존 공개 공고 목록 API와 VPN Mailpit UI 모두 HTTP 200을 확인했다.
- 적용 후 네 자원 target preview(`--refresh --expect-no-changes`)는 변경 없이 종료했다.
  전체 stack의 범위 밖 차이를 해소한 것은 아니다.
- 로컬 테스트 474 passed, 5 skipped; Ruff와 diff whitespace 검사 통과.
- 사용자가 허용 이메일 OTP 로그인 후 메일함 접근 성공을 확인했다.
  실시간 갱신과 허용되지 않은 이메일의 실제 로그인 거절은 별도 확인하지 않았다.
  OTP/쿠키는 채팅이나 테스트 로그로 수집하지 않는다.
- 구현 브랜치는 `codex/MAT-248-mailpit-access`다. 사용자는 이 변경의 커밋/PR 생성을
  승인했고, infra CD 추가 구축은 후속으로 보류했다. 이 작업은 CI/CD나 AWS 코드를
  변경하지 않는다.
- Mailpit 코드·shared 설정이 없는 이전 checkout에서 적용하면 새 구성이 되돌려지거나
  보호 자원 삭제 오류가 날 수 있다. 이 변경을 반영한 checkout만 사용하고, 병합 후에도
  범위 밖 AWS 계획을 별도 검토하기 전까지 전체 `pulumi up`을 실행하지 않는다.
