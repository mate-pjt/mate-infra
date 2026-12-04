# 변경 증거

infra PR도 사용자가 확인할 증거를 남긴다. pstack의 Prove It Works를 Mate infra에서 지키는 방법이다.
infra에는 보여 줄 화면이 없으므로 `mode: unavailable`이 기본이고, 테스트 결과나 `pulumi preview` diff로 증명한다.

## 흐름

1. **테스트.** 바뀐 리소스·ops 스크립트를 pytest(Pulumi mock, 합성 설정)로 확인한다. 실제 AWS·Cloudflare·운영 DB에 접속하지 않는다.
2. **preview(필요할 때).** 실제 리소스 입력이 바뀌면 `pulumi preview --stack <shared|test|prod> --diff` 결과로 바뀌는 리소스를 보여 준다. preview는 클라우드 자격증명이 필요하므로 사용자가 승인한 환경(사용자 Mac 등)에서 사용자가 실행하거나 실행을 승인한다. mate-dev에는 자격증명이 없다. `pulumi up`은 증거를 위해서도 실행하지 않는다.
3. **확인.** 로그를 직접 열어 기대한 리소스 변경(생성·수정·교체·삭제 수)과 테스트 결과가 보이는지 확인한다. 로그에 비밀값·계정 ID·토큰이 있으면 지운 뒤에 쓴다.
4. **업로드(선택).** 로그·캡처를 남길 때는 `.agents/bin/evidence-upload <key> <파일...>`. 폴더는 링크가 있는 누구나 볼 수 있으므로 비밀값이 없는 파일만 올린다.
5. **설명.** 해당 Plane 이슈에 댓글로 시나리오, 기대 → 실제 결과, 근거, 링크를 남긴다. 파일은 첨부하지 않는다.
6. **manifest.** `.agents/local/pr-evidence/<key>.json`(git 추적 안 함)을 commit 직전 상태로 만든다. `.agents/bin/workflow guard commit`이 검사한다.
7. **PR.** 본문 `## 화면 증거`에 "화면 없음(unavailable)"과 대체 검증(테스트·preview 결과)을 적는다.

## 도구 준비 (mate-dev에 한 번)

- `rclone`(`~/.local/bin`)과 Drive remote `mate-evidence:`(scope `drive.file`). 업로드할 때만 필요하다.

## manifest

```json
{
  "issue": "<key>", "head": "<git HEAD>", "subject_sha256": "<.agents/bin/pr-evidence.py의 subject_digest>",
  "mode": "unavailable", "environment": "...", "captured_at": "<ISO-8601>", "scenario": "...", "limitations": "...",
  "unavailable_reason": "infra 변경이라 화면 없음",
  "alternative_validation": [{"command": "uv run pytest -q tests/test_x.py", "result": "PASS", "log_path": "<로컬 절대경로>", "sha256": "..."}]
}
```

캡처를 남기는 드문 경우에는 `mode: ui`와 `artifacts`(path, sha256, url)를 쓴다.
