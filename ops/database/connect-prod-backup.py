"""서버 운영 DB의 백업을 S3에도 저장하게 연결한다.

사용자 Mac에서 mate-admin AWS 프로필로 한 번 실행한다. 버킷과 계정은 Pulumi(prod)가 먼저 만들어야 한다.

1. 백업 암호를 SSM(BACKUP_PARAMETER)에 보관한다. 서버가 고장 나도 이 암호로 백업을 풀 수 있다.
2. 백업 계정의 접근 키를 만들어 서버의 pgbackrest.conf에만 넣는다. 화면에는 출력하지 않는다.
3. 서버에서 S3에 변경 기록이 실제로 저장되는지 확인한다. 실패하면 설정과 키를 원래대로 되돌린다.
4. S3에 첫 전체 백업을 만든다. 이것이 있어야 S3만으로 복구할 수 있다. 회선에 따라 몇 시간 걸릴 수 있다.

중간에 끊겼으면 같은 명령을 다시 실행한다. 서버에 S3 설정이 이미 있으면 키를 새로 만들지 않고 3의 확인부터 다시 한다.
"""

import argparse
import hashlib
import importlib.util
import json
import shlex
import subprocess
import time
from pathlib import Path

HOST = "mate-service"
CONF = "/etc/mate/prod/postgres/pgbackrest.conf"
BACKUP_PARAMETER = "/mate/prod/database-backup/cipher"
PREFIX = "mate-prod-database-backup"
PGBACKREST = "docker exec -u postgres mate-prod-postgres pgbackrest --stanza=mate"

_spec = importlib.util.spec_from_file_location(
    "prod_readonly", Path(__file__).with_name("readonly-prod.py")
)
readonly = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(readonly)


def repo_settings(bucket, key, secret, cipher):
    """S3 저장소(repo2) 설정. [mate] 항목보다 앞에 들어가야 한다."""
    return f"""repo2-type=s3
repo2-path=/mate
repo2-s3-bucket={bucket}
repo2-s3-endpoint=s3.ap-northeast-2.amazonaws.com
repo2-s3-region=ap-northeast-2
repo2-s3-key={key}
repo2-s3-key-secret={secret}
repo2-cipher-type=aes-256-cbc
repo2-cipher-pass={cipher}
repo2-retention-full=4
repo2-bundle=y
repo2-block=y

"""


def remote(script, text="", timeout=600):
    """mate-service에서 root로 실행한다. 비밀값은 표준 입력으로만 넘긴다."""
    result = subprocess.run(
        ["ssh", HOST, "sudo bash -c " + shlex.quote(f"set -euo pipefail; {script}")],
        input=text,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if result.returncode:
        raise RuntimeError("서버 작업 실패. 비밀값 보호를 위해 상세 출력은 생략했습니다.")
    return result.stdout


def only(names, what):
    """PREFIX로 시작하는 이름이 정확히 하나일 때만 돌려준다."""
    found = [name for name in names if name.startswith(PREFIX)]
    if len(found) != 1:
        raise RuntimeError(f"백업 {what}이(가) {len(found)}개입니다. pulumi up을 먼저 확인하세요.")
    return found[0]


def write_conf(text):
    """백업 설정을 바꾼다. 전송이 끊겨도 원래 설정이 남도록, 다 받은 것을 확인한 뒤에만 옮겨 쓴다.

    컨테이너가 같은 파일을 보고 있으므로 파일을 바꿔 끼우지 않고 내용만 다시 쓴다.
    """
    digest = hashlib.sha256(text.encode()).hexdigest()
    remote(
        "umask 077; new=$(mktemp /etc/mate/prod/postgres/.pgbackrest.XXXXXX); trap 'rm -f \"$new\"' EXIT;"
        f' cat > "$new"; echo "{digest}  $new" | sha256sum -c --status; cat "$new" > {CONF}',
        text,
    )


def backup_running():
    """서버에서 다른 백업이 돌고 있는지 본다."""
    info = json.loads(remote(f"{PGBACKREST} --output=json info"))
    return bool(info) and info[0]["status"]["lock"]["backup"]["held"]


def check_repository():
    """저장소를 준비하고 변경 기록이 실제로 저장되는지 확인한다. 여러 번 해도 된다."""
    # 새 접근 키가 AWS 전체에 퍼지는 데 시간이 걸려, 정상이어도 처음 몇 번은 거절될 수 있다.
    for remaining in range(11, -1, -1):
        try:
            remote(f"{PGBACKREST} stanza-create >/dev/null; {PGBACKREST} check >/dev/null")
            return
        except RuntimeError:
            if not remaining:
                raise
            time.sleep(10)


def attempt(action):
    """되돌리기 한 단계를 실행하고 성공했는지만 돌려준다. 한 단계가 실패해도 다음 단계를 하기 위해서다."""
    try:
        action()
        return True
    except Exception:
        return False


def delete_key(profile, user, key_id):
    """백업 계정의 접근 키를 지운다."""
    command = ["aws", "--profile", profile, "iam", "delete-access-key"]
    command += ["--user-name", user, "--access-key-id", key_id]
    subprocess.run(command, capture_output=True, timeout=45, check=True)


def connect(profile, conf, cipher):
    """접근 키를 만들어 S3 저장소를 서버 설정에 넣는다. 실패하면 되돌린다."""

    def aws(*command):
        return readonly.bootstrap.aws(profile, *command)

    bucket = only([b["Name"] for b in aws("s3api", "list-buckets")["Buckets"]], "버킷")
    user = only([u["UserName"] for u in aws("iam", "list-users")["Users"]], "계정")
    # 서버에 S3 설정이 없으므로 남아 있는 키는 앞서 중단된 실행이 만든 것이다. 쓰는 곳이 없어 지운다.
    for old in aws("iam", "list-access-keys", "--user-name", user)["AccessKeyMetadata"]:
        delete_key(profile, user, old["AccessKeyId"])
    key = aws("iam", "create-access-key", "--user-name", user)["AccessKey"]
    added = repo_settings(bucket, key["AccessKeyId"], key["SecretAccessKey"], cipher)
    try:
        write_conf(conf.replace("\n[mate]\n", f"\n{added}[mate]\n"))
        check_repository()
    except Exception:
        deleted = attempt(lambda: delete_key(profile, user, key["AccessKeyId"]))
        restored = attempt(lambda: write_conf(conf))
        raise RuntimeError(
            "S3 연결 확인에 실패했습니다."
            f" 접근 키 삭제: {'완료' if deleted else f'실패(계정 {user}의 키를 직접 지우세요)'},"
            f" 서버 설정 되돌리기: {'완료' if restored else f'실패({CONF}의 repo2 줄을 지우세요)'}"
        ) from None


def full_backup():
    """S3에 전체 백업을 만들고, 실제로 있는지 확인한다."""
    try:
        remote(f"{PGBACKREST} --repo=2 --type=full backup >/dev/null", timeout=6 * 3600)
        info = json.loads(remote(f"{PGBACKREST} --repo=2 --output=json info"))
        done = any(b["type"] == "full" and not b["error"] for b in info[0]["backup"])
    except Exception:
        done = False
    if not done:
        raise RuntimeError(
            "S3는 연결됐지만 전체 백업을 확인하지 못했습니다. 운영으로 전환하지 마세요."
            " 연결만 끊긴 것이면 서버에서 백업이 아직 돌고 있을 수 있습니다. 한참 뒤 같은 명령을 다시 실행하세요."
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", default="mate-admin")
    parser.add_argument("--apply", action="store_true", required=True)
    args = parser.parse_args()
    account = readonly.bootstrap.aws(args.profile, "sts", "get-caller-identity")["Account"]
    if account != "777171525176":
        raise RuntimeError("Mate AWS 계정이 아닙니다.")
    lock = readonly.hold_single_run_lock()  # noqa: F841 - 프로세스가 끝날 때까지 잠금을 쥔다.
    readonly.remove_leftover_requests()
    conf = remote(f"cat {CONF}")
    if conf.count("\n[mate]\n") != 1:
        raise RuntimeError("백업 설정 파일이 예상한 모양이 아닙니다.")
    if backup_running():
        raise RuntimeError(
            "서버에서 백업이 아직 돌고 있습니다. 끝난 뒤 같은 명령을 다시 실행하세요."
        )
    ciphers = [line.partition("=")[2] for line in conf.splitlines() if "-cipher-pass=" in line]
    if len(set(ciphers)) != 1:
        raise RuntimeError("백업 설정 파일의 암호가 예상과 다릅니다.")
    # 다시 실행할 때도 저장해, 아래 PASS가 나오면 SSM의 암호가 지금 쓰는 암호와 같게 한다.
    readonly.put_parameter(
        args.profile,
        ciphers[0],
        BACKUP_PARAMETER,
        "서버 운영 DB 백업 암호 (ops/database/connect-prod-backup.py)",
    )
    if "\nrepo2-" not in conf:
        connect(args.profile, conf, ciphers[0])
    elif not attempt(check_repository):
        raise RuntimeError(
            f"서버에 S3 설정이 있지만 연결되지 않습니다. {CONF}의 repo2 줄과 백업 계정의 접근 키를 확인하세요."
        )
    print("S3 연결 완료. 전체 백업을 만듭니다. 창을 닫지 마세요.", flush=True)
    full_backup()
    print("PASS: S3에 전체 백업과 변경 기록이 있습니다. 백업 암호는 SSM에도 보관했습니다.")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # 예외 traceback·하위 명령 출력에 비밀값이 섞이지 않게 한다.
        if isinstance(error, RuntimeError):
            raise SystemExit(str(error)) from None
        raise SystemExit("작업 실패. 비밀값 보호를 위해 상세 오류를 생략했습니다.") from None
