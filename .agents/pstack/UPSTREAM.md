# pstack (vendored subset)

- Source: https://github.com/cursor/plugins/tree/main/pstack (pstack 0.15.50)
- Commit: eb55343ae3a4756eb49fee9367d1e870992414b4
- License: MIT (LICENSE, Copyright (c) 2026 Lauren Tan)

Mate backend에 필요한 스킬만 가져왔다. 첫 commit은 원본 그대로이고, Claude Code·Mate에 맞춘 수정은 다음 commit에 있다.
가져오지 않은 것: Cursor 설정·도움말(setup-pstack, poteto-help), 다중 모델 패널(arena, swarm), 프론트·TS 전용(statechart, typescript-best-practices, visual-parity 등), 기타 플레이북.
추가로 가져온 것: correct(2026-12-02, 같은 commit의 원본 그대로). 반복 실수를 검사로 바꾸는 절차이고, Mate의 예외 처리 방식(얼린 목록)은 AGENTS.md를 따른다.

이 저장소에 맞춘 수정(2026-12-04): backend 전용 문구(Gradle, Kotlin, Spring, mate-web-reference 화면)를 Pulumi·Python·pytest 기준으로 바꿨다.
