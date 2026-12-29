#!/bin/sh
# Ieum 설치·판 올리기. 한 번 치면 끝난다.
#
#   ./install.sh                              물어보면서 깐다
#   ./install.sh --url https://ieum.example.com --yes    안 물어보고 깐다
#   ./install.sh --version 1.2.2              깔린 것을 그 판으로 올린다
#
# **이미지는 빌드하지 않고 당긴다.** 설치한 사람과 우리가 같은 바이트를
# 돌려야 "무엇이 돌고 있냐" 에 답할 수 있다.
#
# 이 스크립트는 두 가지만 만든다: `.env`(비밀이 들어 있다, 0600)와
# `compose.yml`(같은 판의 것이 옆에 있으면 그것을 쓰고, 아니면 그 판의 것을 받아 온다).
# 나머지는 전부 `docker compose` 가 한다 — 그래서 이 스크립트 없이도
# 다룰 수 있다.

set -eu

VERSION_DEFAULT="1.2.2"
IMAGE_OWNER_DEFAULT="pan889"
PORT_DEFAULT="8080"
RAW_BASE="https://raw.githubusercontent.com/pan889/Ieum"

say()  { printf '%s\n' "$*"; }
step() { printf '\n\033[1m▸ %s\033[0m\n' "$*"; }
warn() { printf '\033[33m! %s\033[0m\n' "$*" >&2; }
die()  { printf '\033[31m✗ %s\033[0m\n' "$*" >&2; exit 1; }

usage() {
    cat <<'USAGE'
사용법: install.sh [옵션]

  --url URL         브라우저에 칠 주소. 예) https://ieum.example.com
                    포트가 붙어 있으면 그 포트로 연다. 없으면 8080 으로 열고
                    앞에 세운 프록시가 그리로 넘기면 된다.
  --port N          여는 포트를 직접 정한다 (--url 에서 뽑은 값을 덮는다)
  --bind ADDR       그 포트를 묶을 주소. 앞에 프록시가 있는 주소(https 등)면
                    기본이 127.0.0.1 이고, 바로 여는 주소면 0.0.0.0 이다.
                    프록시가 다른 기계나 컨테이너에 있으면 0.0.0.0 을 주고
                    그 포트는 방화벽으로 프록시에게만 연다
  --version V       깔거나 올릴 판. 예) 1.2.2
  --owner NAME      이미지를 받아올 GitHub 소유자 (포크용). 기본 pan889
  --dir PATH        설치할 자리. 기본은 지금 디렉터리
  --admin EMAIL     첫 관리자 메일. 기본 admin@example.com
  --yes             안 물어본다 (기본값과 옵션만으로 진행)
  --help            이 도움말
USAGE
}

# ── 옵션 ────────────────────────────────────────────────────────
url=""; port=""; bind=""; version=""; owner=""; dir="."; admin=""; assume_yes=0
while [ $# -gt 0 ]; do
    case "$1" in
        --url)     url="${2:?--url 에 값이 없다}"; shift 2 ;;
        --port)    port="${2:?--port 에 값이 없다}"; shift 2 ;;
        --bind)    bind="${2:?--bind 에 값이 없다}"; shift 2 ;;
        --version) version="${2:?--version 에 값이 없다}"; shift 2 ;;
        --owner)   owner="${2:?--owner 에 값이 없다}"; shift 2 ;;
        --dir)     dir="${2:?--dir 에 값이 없다}"; shift 2 ;;
        --admin)   admin="${2:?--admin 에 값이 없다}"; shift 2 ;;
        --yes|-y)  assume_yes=1; shift ;;
        --help|-h) usage; exit 0 ;;
        *) usage >&2; die "모르는 옵션: $1" ;;
    esac
done

# ── 있어야 하는 것 ──────────────────────────────────────────────
step "무엇이 있는지 본다"

command -v docker >/dev/null 2>&1 \
    || die "docker 가 없다. https://docs.docker.com/engine/install/ 을 먼저 본다."

# v1 의 `docker-compose` 로는 안 된다. 이 파일은 Compose 규격의 요즘 문법
# (`configs.content`, `depends_on.condition`)을 쓴다.
docker compose version >/dev/null 2>&1 \
    || die "docker compose(v2) 가 없다. 도커 엔진을 최신으로 올리거나 compose 플러그인을 깐다."

docker info >/dev/null 2>&1 \
    || die "도커 데몬에 못 붙는다. 데몬이 떠 있는지, 이 계정이 docker 를 쓸 수 있는지 본다."

say "docker $(docker version --format '{{.Server.Version}}' 2>/dev/null || echo '?') / compose $(docker compose version --short 2>/dev/null || echo '?')"

mkdir -p "$dir"
dir=$(CDPATH='' cd -- "$dir" && pwd)
env_file="$dir/.env"
compose_file="$dir/compose.yml"

# 무작위 비밀. **여기서 만든 것이 곧 그 설치본의 뿌리 키다.**
#
# `if ... fi | tr` 로 짜지 않는다. 파이프는 서브셸이라 그 안의 `die` 가
# 스크립트를 못 죽이고, 그러면 **빈 비밀 키가 .env 에 적힌다.**
rand() {
    _raw=""
    if command -v openssl >/dev/null 2>&1; then
        _raw=$(openssl rand -base64 48)
    elif [ -r /dev/urandom ] && command -v base64 >/dev/null 2>&1; then
        _raw=$(head -c 48 /dev/urandom | base64)
    else
        die "무작위 값을 만들 방법이 없다 (openssl 도 base64 도 없다)."
    fi
    _out=$(printf '%s' "$_raw" | tr -d '\n=+/' | cut -c1-40)
    # 32자 미만이면 IEUM_SECRET_KEY 검사에서 앱이 기동을 거부한다.
    # 조용히 짧은 값을 쓰느니 여기서 멈춘다.
    [ "${#_out}" -ge 32 ] || die "무작위 값이 너무 짧게 나왔다 (${#_out}자)."
    printf '%s' "$_out"
}

# `.env` 에서 한 줄 읽는다. 없으면 빈 문자열.
#
# `A && B || C` 로 안 쓴다 — B 가 실패해도 C 가 돌아서 "없음" 과 "읽다 실패"
# 가 같은 값이 된다.
env_get() {
    [ -f "$env_file" ] || return 0
    # 사람이 고친 파일이라 따옴표를 둘렀을 수 있다. compose 는 떼고 읽으므로
    # 여기서도 떼야 같은 값을 본다. 같은 이름이 두 번이면 compose 는 뒤의 것을 쓴다.
    sed -n "s/^$1=//p" "$env_file" | tail -1 \
        | sed -e 's/[[:space:]]*$//' -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'\$/\1/"
}

# `.env` 의 한 줄을 갈아 끼운다. 없으면 끝에 붙인다.
#
# **임시 파일에도 비밀이 전부 들어간다.** `.env` 를 통째로 베끼기 때문이다.
# 기본 umask 로 만들면 0644 가 되고, 그 몇 밀리초 동안 같은 호스트의 아무
# 계정이나 시크릿 키·DB 비밀번호·스토리지 열쇠를 읽을 수 있다. 원본은
# 0600 인데 사본만 열리는 셈이다.
#
# 값은 환경으로 넘긴다. sed 의 치환에 넣으면 주소의 `/` 와 `&` 가 문법이 된다.
env_set() {
    _umask=$(umask)
    umask 077
    _tmp="$env_file.tmp.$$"
    _key="$1" _value="$2" awk '
        BEGIN { key = ENVIRON["_key"]; line = key "=" ENVIRON["_value"] }
        index($0, key "=") == 1 { if (!done) print line; done = 1; next }
        { print }
        END { if (!done) print line }
    ' "$env_file" > "$_tmp" || { rm -f "$_tmp"; umask "$_umask"; die ".env 를 못 고쳤다: $1"; }
    umask "$_umask"
    # 원본의 권한을 지키려고 **덮어쓴다**(`mv` 는 임시 파일의 것을 가져온다).
    cat "$_tmp" > "$env_file" && rm -f "$_tmp"
}

# 주소의 포트. 안 적혀 있으면 브라우저가 쓰는 기본값이다.
url_port() {
    _hostport="${1#*://}"; _hostport="${_hostport%%/*}"
    _hostport="${_hostport##*]}"   # IPv6 리터럴(`[::1]`)의 콜론은 포트가 아니다
    case "$_hostport" in
        *:*) printf '%s' "${_hostport##*:}" ;;
        *) case "$1" in https://*) printf 443 ;; *) printf 80 ;; esac ;;
    esac
}

is_loopback() {
    case "$1" in 127.*|localhost|::1|"[::1]") return 0 ;; *) return 1 ;; esac
}

# nginx 앞에 프록시가 하나 더 있는가. `$1` 주소, `$2` 여는 포트.
#
# https 면 그렇다 — 여기는 TLS 를 안 끝낸다. http 라도 **사람이 치는 포트와
# 여는 포트가 다르면** 누군가 그 사이에서 넘겨주고 있다(`http://ieum.corp` 를
# 8080 으로 여는 경우).
behind_proxy() {
    case "$1" in https://*) return 0 ;; esac
    [ "$(url_port "$1")" != "$2" ]
}

# 접속자 IP 를 읽을 때 믿는 프록시 수. 우리 nginx 하나, 앞에 있으면 하나 더.
hops_for() {
    if behind_proxy "$1" "$2"; then printf 2; else printf 1; fi
}

fresh=1
[ -f "$env_file" ] && fresh=0

# **처음 까는 일이 끝까지 못 간 자리인가.** `.env` 가 있다는 것만으로 "이미
# 깔려 있다" 고 보면, 이미지를 당기다 멈춘 뒤 다시 친 사람은 관리자 계정을
# 끝내 못 보고 고쳐 준 주소도 무시당한다. 처음 기동이 끝나야 이 표시를 지운다.
pending="$dir/.install-pending"
resume=0
[ "$fresh" -eq 0 ] && [ -f "$pending" ] && resume=1

# ── 판 ──────────────────────────────────────────────────────────
if [ -z "$version" ]; then
    version=$(env_get IEUM_VERSION)
    [ -n "$version" ] || version="$VERSION_DEFAULT"
fi
if [ -z "$owner" ]; then
    owner=$(env_get IEUM_IMAGE_OWNER)
    [ -n "$owner" ] || owner="$IMAGE_OWNER_DEFAULT"
fi

# 판과 소유자는 **이미지 이름과 URL 에 그대로 들어간다.** 이상한 글자가
# 섞이면 그 자리가 아니라 한참 뒤 docker 나 sed 에서 알아보기 힘든 모양으로
# 터진다. 도커 태그가 받는 글자만 통과시킨다.
case "$version" in
    ""|*[!A-Za-z0-9._-]*) die "판 이름에 못 쓰는 글자가 있다: '$version'" ;;
esac
case "$owner" in
    ""|*[!A-Za-z0-9._-]*) die "소유자 이름에 못 쓰는 글자가 있다: '$owner'" ;;
esac

# ── 주소 ────────────────────────────────────────────────────────
old_version=$(env_get IEUM_VERSION)
if [ "$fresh" -eq 0 ]; then
    # **비밀은 다시 만들지 않는다.** IEUM_SECRET_KEY 가 바뀌면 그 키로 푼
    # 것들(MFA 시크릿·웹훅 시크릿)이 통째로 못 읽는 값이 된다.
    [ -n "$(env_get IEUM_SECRET_KEY)" ] \
        || die ".env 는 있는데 IEUM_SECRET_KEY 가 없다. 손으로 고친 파일 같다 — 지우지 말고 살펴본다."
fi

if [ "$resume" -eq 1 ]; then
    step "지난번에 끝까지 못 간 설치를 이어서 한다"
    say "$dir 의 .env 를 그대로 쓴다 (판 ${old_version:-?} → $version)"
    old_admin=$(env_get SEED_ADMIN_EMAIL)
    if [ -n "$admin" ] && [ "$admin" != "$old_admin" ]; then
        # 지난번에 시드까지 갔으면 계정이 이미 있다. 메일만 바꾸면 관리자가 둘이 된다.
        warn "첫 관리자는 .env 의 $old_admin 그대로다 (--admin 은 안 먹는다)."
    fi
elif [ "$fresh" -eq 0 ]; then
    step "이미 깔려 있다 — 판을 올린다"
    say "$dir 에 설치본이 있다 (판 ${old_version:-?} → $version)"
    for ignored in "$url" "$port" "$bind" "$admin"; do
        [ -z "$ignored" ] || {
            warn "주소·포트·계정 옵션은 이미 깔린 설치본에는 안 먹는다."
            warn "고치려면 $env_file 의 IEUM_PUBLIC_URL·IEUM_HTTP_PORT·IEUM_HTTP_BIND 를 고친다."
            break
        }
    done
else
    step "어디로 접속할지 정한다"
    if [ -z "$url" ] && [ "$assume_yes" -eq 0 ] && [ -t 0 ]; then
        say "브라우저 주소창에 칠 주소를 적는다. 이 값이 로그인 쿠키·첨부 링크·"
        say "메일 안의 링크에 그대로 들어간다 — 나중에 바꾸려면 .env 를 고쳐야 한다."
        printf '주소 [http://localhost:%s]: ' "$PORT_DEFAULT"
        read -r answer || answer=""
        url="$answer"
    fi
    [ -n "$url" ] || url="http://localhost:$PORT_DEFAULT"
fi

# 이어서 하는 설치는 **고쳐 준 것만** 바꾼다. 주소를 새로 줬으면 포트와 묶을
# 주소도 그 주소에서 다시 정한다.
set_address="$fresh"
if [ "$resume" -eq 1 ] && [ -n "$url$port$bind" ]; then
    set_address=1
    if [ -z "$url" ]; then
        url=$(env_get IEUM_PUBLIC_URL)
        [ -n "$port" ] || port=$(env_get IEUM_HTTP_PORT)
        [ -n "$bind" ] || bind=$(env_get IEUM_HTTP_BIND)
    fi
fi

if [ "$set_address" -eq 1 ]; then
    # 끝의 `/` 는 뗀다. 안 떼면 CORS 오리진이 안 맞고 링크에 `//` 가 낀다.
    while [ "${url%/}" != "$url" ]; do url="${url%/}"; done
    case "$url" in
        http://*|https://*) ;;
        *) die "주소는 http:// 또는 https:// 로 시작해야 한다: $url" ;;
    esac

    # 포트를 주소에서 뽑는다. 없으면 앞에 프록시가 있다는 뜻이라 8080 으로 연다.
    if [ -z "$port" ]; then
        hostport="${url#*://}"; hostport="${hostport%%/*}"
        case "$hostport" in
            *:*) port="${hostport##*:}" ;;
            *)   port="$PORT_DEFAULT" ;;
        esac
    fi
    # 숫자가 아니면 여기서 잡는다. compose 까지 가면 "invalid published port"
    # 라는, 무엇을 잘못 쳤는지 안 알려 주는 오류가 난다. IPv6 리터럴 주소
    # (`http://[::1]`)를 넣었을 때 여기로 떨어진다.
    case "$port" in
        ""|*[!0-9]*) die "포트가 숫자가 아니다: '$port' — --port 로 직접 준다" ;;
    esac
    if [ "$port" -lt 1 ] || [ "$port" -gt 65535 ]; then
        die "포트 범위를 벗어났다: $port"
    fi

    # **앞에 프록시가 있으면 이 기계에서만 붙게 연다.** 밖으로 열어 두면 프록시를
    # 건너뛰고 이 포트로 바로 들어와 `X-Forwarded-For` 를 마음대로 적을 수 있고,
    # 그러면 IP 로 세는 로그인 제한이 안 먹는다.
    if [ -z "$bind" ]; then
        if behind_proxy "$url" "$port"; then bind="127.0.0.1"; else bind="0.0.0.0"; fi
    fi
    [ -n "$admin" ] || admin="admin@example.com"
fi

# ── compose.yml ─────────────────────────────────────────────────
#
# **판을 올릴 때마다 그 판의 것으로 갈아 끼운다.** 처음 깔 때만 놓으면, 새 판이
# 서비스를 하나 늘리거나 헬스체크를 고쳐도 옛 파일이 그대로 남아서 이미지만
# 새것이 된다 — 그 어긋남은 몇 달 뒤 엉뚱한 증상으로 나타난다.
#
# 그래서 이 파일은 **우리 것**이다. 고칠 것이 있으면 `compose.override.yml` 에
# 적는다 — compose 가 알아서 겹쳐 읽고, 이 스크립트는 그 파일을 건드리지 않는다.
#
# 어디서 가져오나:
#
# - 스크립트 옆에 compose.yml 이 있고 그곳이 설치 자리가 **아니면**(저장소
#   체크아웃, 풀어 둔 묶음) 그것을 복사한다 — 스크립트와 같이 온 한 벌이다.
#   **이 스크립트의 판이 놓을 판과 같을 때만** 그렇다. 다르면 이미지와 설정이
#   서로 다른 판이 된다. 이음의 compose.yml 인지도 본다 — 홈 디렉터리 같은 데서
#   스크립트만 받아 치면 옆에 있는 것은 남의 스택일 수 있다.
# - 그 밖에는 **그 판의 태그에서 받는다.** 설치 자리에서 `./install.sh --version X`
#   를 치는 판올림이 여기에 든다. 예전에는 이 경우를 "이미 이 자리에 있다" 로
#   보고 지나갔다 — 안내대로 판을 올리면 이미지만 새것이 되고 compose.yml 과
#   install.sh 는 옛 판 그대로 남았다. 바로 위 단락이 막으려던 어긋남이다.
#
# **.env 를 고치기 전에** 놓는다. 받다가 끊겨 멈췄는데 .env 의 판만 새것이면,
# 다음 `docker compose up` 이 옛 compose.yml 로 새 이미지를 띄운다. 반대쪽도
# 막는다 — 이미지를 못 당기면 compose.yml 을 옛것으로 되돌린다(`rollback`).
step "compose.yml 을 놓는다"
# 둘 다 **실제 경로**로 견준다. 심볼릭 링크를 거쳐 들어오면 논리 경로가 달라서
# 같은 자리를 다른 자리로 본다.
script_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
dir_real=$(CDPATH='' cd -- "$dir" && pwd -P)
self="$dir/install.sh"

# 다 받은 뒤에만 제자리로 옮긴다. 받다 끊기면 반쪽짜리 파일이 남는다.
fetch() {
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL "$1" -o "$2" || { rm -f "$2"; return 1; }
    elif command -v wget >/dev/null 2>&1; then
        wget -qO "$2" "$1" || { rm -f "$2"; return 1; }
    else
        die "curl 도 wget 도 없다. v$version 의 compose.yml·install.sh 를 손으로 받아 $dir 에 둔다."
    fi
}

# 이미지를 다 당기기 전에 멈추면 옛 compose.yml 을 되돌린다. 끊긴 것(Ctrl-C)도
# 같다 — dash 는 신호로 죽을 때 EXIT 를 안 부르므로 신호를 exit 로 바꾼다.
backup="$compose_file.old.$$"
rollback() {
    [ ! -f "$backup" ] || mv "$backup" "$compose_file"
}
trap rollback EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP
[ ! -f "$compose_file" ] || cp -p "$compose_file" "$backup"

# 설치 자리가 **자기 판올림 도구를 들고 있게** 한다. 안 그러면 마지막에
# 찍어 주는 `./install.sh --version …` 이 그 디렉터리에서 안 먹는다.
#
# `mv` 로 갈아 끼운다 — `cp` 로 덮으면 지금 **자기 자신을 실행 중인** 파일을
# 제자리에서 고치는 것이 되고, sh 는 스크립트를 조금씩 읽으므로 남은 부분이
# 어긋난다. 이름 바꾸기는 열려 있는 inode 를 안 건드린다.
#
# `$0` 이 파일이 아니면(`… | sh -s`) 옆이라는 것이 없다.
if [ "$script_dir" != "$dir_real" ] && [ -f "$0" ] \
    && [ "$version" = "$VERSION_DEFAULT" ] \
    && grep -q '/ieum-api:' "$script_dir/compose.yml" 2>/dev/null; then
    cp "$script_dir/compose.yml" "$compose_file"
    say "$script_dir/compose.yml 에서 복사했다"
    cp "$0" "$self.new.$$"
    chmod +x "$self.new.$$"
    mv "$self.new.$$" "$self"
else
    remote="$RAW_BASE/v$version/deploy/install"
    say "$remote 에서 받는다"
    fetch "$remote/compose.yml" "$compose_file.new.$$" \
        || die "compose.yml 을 못 받았다. v$version 태그가 있는지 본다."
    fetch "$remote/install.sh" "$self.new.$$" \
        || { rm -f "$compose_file.new.$$"; die "install.sh 를 못 받았다. v$version 태그가 있는지 본다."; }
    # 받은 것이 셸 스크립트인지 본다. 중간의 프록시가 오류 화면을 200 으로
    # 주는 일이 있다 — 그것을 판올림 도구 자리에 놓으면 다음 판올림이 막힌다.
    sh -n "$self.new.$$" 2>/dev/null \
        || { rm -f "$compose_file.new.$$" "$self.new.$$"; die "받은 install.sh 가 셸 스크립트가 아니다: $remote/install.sh"; }
    mv "$compose_file.new.$$" "$compose_file"
    chmod +x "$self.new.$$"
    mv "$self.new.$$" "$self"
fi

# ── .env ────────────────────────────────────────────────────────
if [ "$fresh" -eq 1 ]; then
    step ".env 를 만든다"
    # **비밀을 먼저 변수에 받는다.** `$(rand | cut …)` 이나 heredoc 안의
    # `$(rand)` 로 쓰면 rand 의 `die` 는 명령 치환의 서브셸만 끝내고, 스크립트는
    # 빈 값을 .env 에 적은 채 계속 간다 — 그러면 앱은 빈 비밀 키로 기동을
    # 거부하고(차라리 낫다) 시드는 빈 비밀번호라 관리자를 안 만든다.
    # 단독 대입은 치환의 종료 상태를 그대로 받으므로 여기서 멈출 수 있다.
    secret_key=$(rand) || exit 1
    db_password=$(rand) || exit 1
    s3_secret_key=$(rand) || exit 1
    s3_access_key=$(rand) || exit 1
    admin_password=$(rand) || exit 1
    s3_access_key=$(printf '%s' "$s3_access_key" | cut -c1-20)
    admin_password=$(printf '%s' "$admin_password" | cut -c1-20)
    for _value in "$secret_key" "$db_password" "$s3_secret_key" "$s3_access_key" "$admin_password"; do
        [ "${#_value}" -ge 20 ] || die "무작위 값이 비었거나 너무 짧다 (${#_value}자). .env 를 만들지 않고 멈춘다."
    done
    # 만들어지는 **그 순간부터** 남이 못 읽게 한다. 뒤에서 chmod 를 해도
    # 그 사이의 짧은 창에 비밀이 노출된다. 끝나면 되돌린다 — 안 그러면
    # 이 스크립트가 뒤에 만드는 파일까지 0600 이 된다.
    proxy_hops=$(hops_for "$url" "$port")
    # 표시를 먼저 놓는다. 뒤에 놓으면 그 사이에 끊긴 설치가 "다 깔린 것" 이 된다.
    : > "$pending"
    _umask=$(umask)
    umask 077
    cat > "$env_file" <<ENV
# Ieum 설치 설정. install.sh 가 만들었다.
#
# **이 파일에는 비밀이 들어 있다.** 특히 IEUM_SECRET_KEY 는 세션·MFA·웹훅
# 시크릿을 푸는 뿌리다 — 잃어버리면 그 값들을 되살릴 방법이 없다.
# 백업에 이 파일을 포함한다.

# 당겨 올 판과 소유자.
IEUM_VERSION=$version
IEUM_IMAGE_OWNER=$owner

# 브라우저가 보는 주소. 화면·API·첨부가 다 이 오리진으로 나간다.
IEUM_PUBLIC_URL=$url
IEUM_HTTP_PORT=$port
IEUM_HTTP_BIND=$bind

# 비밀 — 자동 발급.
IEUM_SECRET_KEY=$secret_key
IEUM_DB_PASSWORD=$db_password
IEUM_S3_ACCESS_KEY=$s3_access_key
IEUM_S3_SECRET_KEY=$s3_secret_key

# 첫 관리자. 들어가서 비밀번호를 바꾸고 나면 이 두 줄은 지워도 된다.
SEED_ADMIN_EMAIL=$admin
SEED_ADMIN_PASSWORD=$admin_password

# 메일 — **비워 두면 안 나간다.** 초대·알림·다이제스트가 조용히 멈춘다.
# 쓰려면 아래를 채우고 \`docker compose up -d\` 를 다시 친다.
IEUM_SMTP_HOST=
IEUM_SMTP_PORT=587
IEUM_SMTP_TLS=true
IEUM_SMTP_USER=
IEUM_SMTP_PASSWORD=
IEUM_MAIL_FROM=ieum@example.com

# 웹훅을 **사내망 주소로도** 보낼지. 기본은 막는다 — 웹훅은 이 서버가 대신
# 요청을 보내 주는 기능이고, 전송 기록에 응답 본문 앞부분이 남아 화면에
# 보인다. 둘을 합치면 내부 주소를 아무거나 열어 읽는 도구가 된다.
# 사내 수신처로 보내야 할 때만, 그 위험을 알고 켠다.
IEUM_WEBHOOK_ALLOW_PRIVATE_TARGETS=false

# 접속자 IP 를 읽을 때 믿는 프록시 수. \`X-Forwarded-For\` 를 오른쪽에서 이만큼만
# 믿는다 — 그보다 왼쪽은 접속자가 마음대로 적을 수 있다. 이 설치본의 nginx 가
# 하나, 그 앞에 프록시를 세웠다면(https 주소 등) 하나 더. **틀리게 작으면** 로그인
# 제한이 모두를 프록시 주소 하나로 세어 몇 번의 실패로 전원이 막히고, **틀리게
# 크면** 접속자가 IP 를 꾸며 로그인 제한을 피한다.
IEUM_TRUSTED_PROXY_HOPS=$proxy_hops
ENV
    chmod 600 "$env_file"
    umask "$_umask"
    say "$env_file (0600)"
else
    # 판은 이미지를 당긴 **뒤에** 적는다(아래). 나머지는 손대지 않는다.
    if [ "$set_address" -eq 1 ]; then
        env_set IEUM_PUBLIC_URL "$url"
        env_set IEUM_HTTP_PORT "$port"
        env_set IEUM_HTTP_BIND "$bind"
        env_set IEUM_TRUSTED_PROXY_HOPS "$(hops_for "$url" "$port")"
        say "주소를 $url (포트 $port, $bind)로 고쳤다"
    fi

    # **1.2.1 이하로 깐 .env 에는 이 줄이 없다.** 틀린 값은 양쪽으로 다 나쁘다 —
    # 크면 접속자가 IP 를 꾸며 로그인 제한을 피하고, 작으면 몇 번의 실패로 전원이
    # 막힌다. 그래서 주소와 여는 포트를 보고 정해 적고, 무엇을 적었는지 말한다.
    hops=$(env_get IEUM_TRUSTED_PROXY_HOPS)
    env_url=$(env_get IEUM_PUBLIC_URL)
    env_port=$(env_get IEUM_HTTP_PORT); env_port="${env_port:-$PORT_DEFAULT}"
    expected=$(hops_for "$env_url" "$env_port")
    if [ -z "$hops" ]; then
        env_set IEUM_TRUSTED_PROXY_HOPS "$expected"
        say ".env 에 IEUM_TRUSTED_PROXY_HOPS=$expected 를 적었다 (주소 $env_url, 포트 $env_port 로 정했다)"
        warn "앞에 선 프록시 수가 이와 다르면 .env 에서 고친다: 프록시가 없으면 1, 하나면 2."
    elif [ "$hops" != "$expected" ]; then
        warn ".env 의 IEUM_TRUSTED_PROXY_HOPS 는 $hops 인데, 주소($env_url)와 포트($env_port)로 보면 $expected 같다."
        warn "일부러 정한 값이면 그대로 둔다. 프록시가 없으면 1, 하나면 2 다."
    fi
fi

# 프록시를 믿으면서 이 포트를 밖으로 열어 두면, 프록시를 건너뛰고 들어온 사람의
# 헤더까지 믿게 된다. **고치지는 않는다** — 프록시가 다른 기계에 있으면
# 127.0.0.1 로 바꾸는 순간 그 설치본이 통째로 안 열린다.
final_bind=$(env_get IEUM_HTTP_BIND); final_bind="${final_bind:-0.0.0.0}"
final_port=$(env_get IEUM_HTTP_PORT); final_port="${final_port:-$PORT_DEFAULT}"
if [ "$(env_get IEUM_TRUSTED_PROXY_HOPS)" -ge 2 ] 2>/dev/null; then
    if ! is_loopback "$final_bind"; then
        warn "포트 $final_port 이 $final_bind 로 열려 있다. 프록시를 건너뛰고 이 포트로 바로 들어오면"
        warn "접속자 IP 를 꾸며 로그인 제한을 피할 수 있다."
        warn "  · 프록시가 이 기계에 있으면 .env 의 IEUM_HTTP_BIND 를 127.0.0.1 로 고친다"
        warn "  · 다른 기계나 컨테이너에 있으면 방화벽으로 그 프록시만 붙게 한다"
    elif [ "$set_address" -eq 1 ]; then
        say "포트 $final_port 은 이 기계의 프록시만 붙게 $final_bind 로 연다."
        say "프록시가 다른 기계나 컨테이너에 있으면 .env 의 IEUM_HTTP_BIND 를 0.0.0.0 으로"
        say "고치고(--bind 0.0.0.0 과 같다) 방화벽으로 그 프록시만 붙게 한다."
    fi
fi

# ── 당긴다 ──────────────────────────────────────────────────────
step "이미지를 당긴다 (판 $version)"
# 판과 소유자를 **환경으로** 준다(compose 는 .env 보다 환경을 먼저 본다). 다 당긴
# 뒤에 .env 에 적는다 — 먼저 적으면, 못 당기고 멈췄을 때 다음에 누가 치는
# `docker compose up` 이 없는 이미지를 찾다 멈춘다.
if ! (cd "$dir" && IEUM_VERSION="$version" IEUM_IMAGE_OWNER="$owner" docker compose pull); then
    say ""
    # **어느 이미지가 막혔는지 위의 줄을 보라고 말한다.** 우리 이미지는
    # ghcr.io 에서 오지만 Postgres·Redis·MinIO 는 Docker Hub 에서 온다 —
    # 실제로 Hub 의 익명 내려받기 제한에 걸려 여기서 멈추는 것을 봤다.
    # 원인을 하나로 단정하면 엉뚱한 데를 고치게 된다.
    warn "이미지를 못 당겼다. 위의 줄이 **어느 이미지**에서 막혔는지 말해 준다."
    warn ""
    warn "  ghcr.io/$owner/ieum-* 였다면:"
    warn "    · 그 판이 아직 안 올라갔을 수 있다 (태그 v$version 이 있는지 본다)"
    warn "    · 패키지가 비공개면 'docker login ghcr.io' 로 로그인한 뒤 다시 친다"
    warn "  postgres·redis·minio 였다면:"
    warn "    · Docker Hub 의 익명 내려받기 제한이다. 'docker login' 하거나 잠시 뒤에"
    warn "  둘 다였다면 이 기계가 밖으로 못 나가는 것이다 — 프록시·방화벽을 본다"
    if [ "$fresh" -eq 1 ] || [ "$resume" -eq 1 ]; then
        die "여기서 멈춘다. 고친 뒤 같은 명령을 다시 치면 이어서 한다."
    fi
    die "여기서 멈춘다. 돌던 판(${old_version:-?})은 그대로다."
fi
[ "$(env_get IEUM_VERSION)" = "$version" ] || env_set IEUM_VERSION "$version"
[ "$(env_get IEUM_IMAGE_OWNER)" = "$owner" ] || env_set IEUM_IMAGE_OWNER "$owner"
rm -f "$backup"

# ── 띄운다 ──────────────────────────────────────────────────────
#
# `--force-recreate` 를 쓰는 이유: **compose 는 인라인 설정(`configs.content`)
# 이 바뀐 것을 컨테이너 재생성 조건으로 안 본다.** 재어 봤다 — compose.yml 의
# 프록시 설정을 고치고 `up -d` 를 쳐도 컨테이너 안의 파일은 옛것 그대로다.
# 그러면 판을 올려도 이미지만 새것이 되고 설정은 안 따라간다.
#
# 이 명령은 사람이 일부러 치는 설치·판올림이지 평소의 `up` 이 아니다. 몇 초
# 더 걸리더라도 **파일에 적힌 그대로**를 만들어 놓는 쪽이 맞다.
step "띄운다 (스키마 올리기와 시드가 앱보다 먼저 돈다)"
(cd "$dir" && docker compose up -d --wait --force-recreate) || {
    say ""
    warn "기동이 끝나지 않았다. 무엇이 막혔는지는 로그에 있다:"
    warn "  cd $dir && docker compose logs --tail 50 migrate api"
    die "여기서 멈춘다."
}

rm -f "$pending"

# ── 다 됐다 ─────────────────────────────────────────────────────
public_url=$(env_get IEUM_PUBLIC_URL)
step "다 됐다"
say ""
say "  주소   $public_url"
# 비밀번호 줄은 사람이 이미 지웠을 수 있다(지워도 된다고 안내한다).
if { [ "$fresh" -eq 1 ] || [ "$resume" -eq 1 ]; } && [ -n "$(env_get SEED_ADMIN_PASSWORD)" ]; then
    say "  계정   $(env_get SEED_ADMIN_EMAIL)"
    say "  비밀번호  $(env_get SEED_ADMIN_PASSWORD)"
    say ""
    say "들어가자마자 비밀번호를 바꾼다. 바꾸고 나면 .env 의 SEED_ADMIN_* 두 줄은 지워도 된다."
fi
say ""
say "  로그      cd $dir && docker compose logs -f"
say "  세우기    cd $dir && docker compose down"
say "  판 올리기 cd $dir && ./install.sh --version <판>"
say ""

case "$public_url" in
    http://localhost*|http://127.0.0.1*)
        warn "주소가 localhost 다. 다른 기계에서 열 거라면 .env 의 IEUM_PUBLIC_URL 을"
        warn "그 주소로 고치고 'docker compose up -d' 를 다시 친다 — 지금 값으로는"
        warn "로그인은 되어도 첨부 링크가 남의 기계에서 안 열린다."
        ;;
    http://*)
        warn "http 다. 로그인 쿠키가 평문으로 오간다 — 앞에 TLS 를 세우는 것을 권한다."
        ;;
esac
[ -n "$(env_get IEUM_SMTP_HOST)" ] \
    || warn "SMTP 가 비어 있다. 초대·알림 메일이 안 나간다 (.env 의 IEUM_SMTP_* 를 채운다)."
say ""
say "IEUM_SECRET_KEY 를 백업한다. 잃어버리면 MFA·웹훅 시크릿을 되살릴 수 없다:"
say "  $env_file"
