#!/bin/bash

# 공식 배포본의 버전과 서명자를 고정한다. 키 출처와 갱신 절차는 configuration.md 참고.
install_aws_cli() (
    set -euo pipefail
    cli_version="2.36.40"
    signing_fingerprint="FB5DB77FD5C118B80511ADA8A6310ACC4672475C"

    case "$(uname -m)" in
        aarch64|x86_64) cli_arch=$(uname -m) ;;
        *) echo 'Unsupported AWS CLI architecture.' >&2; exit 1 ;;
    esac

    # 이 설치에서 만든 임시 디렉터리만 정리한다. WireGuard 키와는 별개다.
    installer_dir=$(mktemp -d /tmp/mate-aws-cli.XXXXXXXX)
    trap 'rm -rf -- "$installer_dir"' EXIT
    install -d -m 700 "$installer_dir/gnupg"
    cat > "$installer_dir/signing-key.asc" <<'AWS_CLI_SIGNING_KEY'
__AWS_CLI_PUBLIC_KEY__
AWS_CLI_SIGNING_KEY

    gpg --batch --homedir "$installer_dir/gnupg" --import "$installer_dir/signing-key.asc"
    actual_fingerprint=$(gpg --batch --homedir "$installer_dir/gnupg" \
        --with-colons --fingerprint | awk -F: '$1 == "fpr" {print $10; exit}')
    if [ "$actual_fingerprint" != "$signing_fingerprint" ]; then
        echo 'AWS CLI signing key fingerprint mismatch.' >&2
        exit 1
    fi

    cli_url="https://awscli.amazonaws.com/awscli-exe-linux-${cli_arch}-${cli_version}.zip"
    curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
        --connect-timeout 10 --max-time 180 --retry 3 \
        "$cli_url" --output "$installer_dir/awscliv2.zip"
    curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
        --connect-timeout 10 --max-time 60 --retry 3 \
        "$cli_url.sig" --output "$installer_dir/awscliv2.zip.sig"

    # 검증 실패 시 압축 해제나 설치를 진행하지 않는다.
    gpg --batch --homedir "$installer_dir/gnupg" --verify \
        "$installer_dir/awscliv2.zip.sig" "$installer_dir/awscliv2.zip"
    unzip -q "$installer_dir/awscliv2.zip" -d "$installer_dir"
    "$installer_dir/aws/install" --install-dir /usr/local/aws-cli --bin-dir /usr/local/bin --update
    /usr/local/bin/aws --version
)

install_aws_cli
