#!/bin/bash
# 화면(mate-web-reference)을 mate-service에 배포한다. mate-dev에서 실행한다.
#
# 운영 화면(mate-bid.com): deploy-web.sh <origin/main에 있는 커밋>
# 테스트 화면(dev.mate-bid.com): deploy-web.sh test <origin/dev에 있는 커밋>
#   이미지를 mate-dev에서 만들어 보내고, 새 컨테이너가 정상인지 다른 포트에서 먼저 확인한 뒤 바꾼다.
#   바꾸는 2~10초 동안 화면 요청이 실패할 수 있다. 새 컨테이너가 뜨지 않으면 이전 이미지로 되돌린다.
# 되돌리기: 같은 명령에 이전 커밋을 넣는다.
set -euo pipefail

REPO=${MATE_WEB_REPO:-$HOME/project/mate/mate-web-reference}
HOST=${MATE_WEB_HOST:-mate-service}   # local이면 이 컴퓨터에서 연습한다
usage() { sed -n '2,8p' "$0"; exit 2; }
if [ $# = 1 ] && [ "$1" != test ]; then
    ref=$1 branch=main name=mate-web port=18090
    site=https://mate-bid.com api=https://api.mate-bid.com
elif [ $# = 2 ] && [ "$1" = test ]; then
    ref=$2 branch=dev name=mate-web-test port=18092
    site=https://dev.mate-bid.com api=https://api-test.mate-bid.com
else
    usage
fi

# 이미지 만들기부터 정리까지 한 번에 한 건만 돈다. 겹치면 상대가 방금 보낸 이미지를 지울 수 있다.
# -o: 잠금을 자식(ssh 등)에 물려주지 않아, 끝난 뒤 남은 프로세스가 잠금을 붙잡지 않는다.
if [ -z "${MATE_WEB_DEPLOY_LOCKED:-}" ]; then
    MATE_WEB_DEPLOY_LOCKED=1 flock -n -o -E 75 /tmp/mate-web-deploy-all.lock "$0" "$@" && exit 0 || code=$?
    [ "$code" != 75 ] || echo "다른 화면 배포가 진행 중입니다." >&2
    exit "$code"
fi

git -C "$REPO" fetch -q origin "$branch"
commit=$(git -C "$REPO" rev-parse --verify "$ref^{commit}")
git -C "$REPO" merge-base --is-ancestor "$commit" "origin/$branch" || {
    echo "origin/$branch에 없는 커밋은 배포하지 않습니다: $commit" >&2
    exit 1
}
# 같은 커밋을 다시 배포해도 돌고 있는 이미지나 되돌릴 이미지를 덮어쓰지 않게 배포마다 새 이름을 쓴다.
image=$name:${commit:0:12}-$(date +%Y%m%d%H%M%S)

echo "1/2 이미지 만들기 $image"
git -C "$REPO" archive "$commit" | docker build -q -t "$image" --label mate.web.deploy=1 \
    --build-arg NEXT_PUBLIC_MATE_API_BASE_URL="$api" \
    --build-arg NEXT_PUBLIC_SITE_URL="$site" -

# 서버에서 도는 부분. 이미지는 표준 입력으로 받는다. read는 끝을 만나면 1을 돌려준다.
read -r -d '' remote <<'REMOTE' || true
set -euo pipefail
image=$1 name=$3 port=$4

start() { # 이름 포트 이미지 재시작정책
    docker run -d --name "$1" --restart "$4" -p "127.0.0.1:$2:3000" \
        --memory 1g --cpus 2 --pids-limit 256 --read-only \
        --tmpfs /tmp --tmpfs /app/.next/cache:uid=1000,gid=1000 \
        --cap-drop ALL --security-opt no-new-privileges \
        --log-opt max-size=20m --log-opt max-file=5 "$3" >/dev/null
}
healthy() {
    for _ in $(seq 1 60); do
        case $(docker inspect -f '{{.State.Health.Status}}' "$1" 2>/dev/null) in
            healthy) return 0 ;;
            unhealthy) return 1 ;;
        esac
        sleep 1
    done
    return 1
}

# 연결이 끊겨도 여기서는 계속 돌 수 있어, 배포하는 쪽 잠금과 따로 막는다.
# 이미지를 받기 전에 잠가, 앞선 배포의 정리가 끝나기 전에는 새 이미지가 들어오지 않는다.
exec 9>/tmp/mate-web-deploy.lock
flock -n 9 || { echo "다른 화면 배포가 진행 중입니다." >&2; exit 1; }
if [ "$2" = load ]; then gunzip | docker load -q; fi

# 이름은 다른 이미지로 바뀔 수 있으니, 확인·전환·되돌리기 모두 고유 ID로 띄운다.
image_id=$(docker image inspect -f '{{.Id}}' "$image")

# 운영과 테스트가 확인용 포트를 함께 써서 이름도 같게 둔다. 어느 쪽 배포가 끊겨 남았든 여기서 치운다.
docker rm -f mate-web-candidate >/dev/null 2>&1 || true
start mate-web-candidate 18091 "$image_id" no
if ! healthy mate-web-candidate; then
    docker logs --tail 20 mate-web-candidate >&2 || true
    docker rm -f mate-web-candidate >/dev/null
    echo "새 화면이 뜨지 않아 바꾸지 않았습니다. 지금 화면은 그대로입니다." >&2
    exit 1
fi
docker rm -f mate-web-candidate >/dev/null

# 처음 배포면 빈 값이다. 조회가 실패하면 여기서 멈춰, 되돌릴 이미지를 모른 채 지금 화면을 지우지 않는다.
previous=
current=$(docker ps -aq --filter "name=^/$name\$")
if [ -n "$current" ]; then previous=$(docker inspect -f '{{.Image}}' "$current"); fi
docker rm -f "$name" >/dev/null 2>&1 || true
if start "$name" "$port" "$image_id" unless-stopped && healthy "$name"; then
    echo "배포 완료: $image (이전: ${previous:-없음})"
    # 이 스크립트가 붙인 이름(커밋-시각)과 라벨이 모두 있는 이미지 가운데 지금 것과 바로 전 것만 남긴다.
    # 실패해도 배포 결과는 바뀌지 않는다.
    docker image ls "$name" --no-trunc --filter label=mate.web.deploy=1 --format '{{.ID}} {{.Repository}}:{{.Tag}}' |
        grep -E " $name:[0-9a-f]{12}-[0-9]{14}\$" |
        awk -v now="$image_id" -v before="$previous" '$1 != now && $1 != before { print $2 }' |
        xargs -r docker rmi >/dev/null || true
    exit 0
fi
docker logs --tail 20 "$name" >&2 || true
docker rm -f "$name" >/dev/null 2>&1 || true
if [ -n "$previous" ] && start "$name" "$port" "$previous" unless-stopped && healthy "$name"; then
    echo "새 화면이 멈춰 이전 이미지로 되돌렸습니다: $previous" >&2
else
    echo "화면이 내려가 있습니다. 되돌리지도 못했으니 바로 확인하세요: docker logs $name" >&2
fi
exit 1
REMOTE

echo "2/2 $HOST에서 확인하고 바꾸기"
if [ "$HOST" = local ]; then
    bash -c "$remote" -- "$image" keep "$name" "$port" </dev/null
else
    docker save "$image" | gzip -1 | ssh "$HOST" "bash -c $(printf %q "$remote") -- $image load $name $port"
fi
