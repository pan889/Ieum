"""`install.sh` 를 **실제로 돌려 본다** — docker·curl 은 가짜로 세운다.

이 스크립트의 고장은 읽어서는 잘 안 보이는 자리에 있었다:

- **안내대로 판을 올리면 compose.yml 이 안 바뀌었다.** 끝에 찍어 주는
  `cd <설치 자리> && ./install.sh --version X` 는 스크립트가 설치 자리에서 도는
  경우인데, 그때 옆의 compose.yml 이 곧 설치본의 것이라 "이미 이 자리에 있다"
  로 지나갔다. 이미지만 새 판이 되고 설정은 옛 판으로 남았다.
- **무작위 값을 못 만들어도 설치가 계속됐다.** `$(rand | cut …)` 과 heredoc
  안의 `$(rand)` 는 rand 의 `die` 가 서브셸만 끝내서, 빈 비밀 키와 빈 관리자
  비밀번호가 `.env` 에 적혔다.
- **멈춘 자리에서 다시 치면 다른 일을 했다.** `.env` 가 있다는 것만으로 "이미
  깔려 있다" 로 보아, 이미지를 못 당겨 멈춘 첫 설치를 다시 치면 관리자
  비밀번호를 끝내 안 보여 주고 고쳐 준 주소도 무시했다.

전부 `sh`(우분투에서는 dash)와 `bash` 에서 본다. 설치 안내가 `sh install.sh`
라서 dash 가 실제로 도는 셸이다.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
INSTALL_DIR = REPO / "deploy" / "install"

#: 이 스크립트의 판. 손으로 적으면 판을 올릴 때마다 여기가 붉어진다.
CURRENT = re.findall(
    r'^VERSION_DEFAULT="(.+)"$', (INSTALL_DIR / "install.sh").read_text(encoding="utf-8"), re.M
)[0]

SHELLS = [name for name in ("dash", "bash") if shutil.which(name)]

#: 가짜 docker. 무엇을 물어도 된다고 답한다 — 여기서 보는 것은 파일이다.
#: `$FAKE_REMOTE/fail-pull`·`fail-up` 을 놓으면 그 단계에서 실패한다. 당길 때는
#: 어느 판을 누구 것으로 당기는지 적어 둔다(진짜 compose 처럼 환경이 먼저다).
FAKE_DOCKER = """#!/bin/sh
case "$*" in
    "compose pull"*)
        echo "${IEUM_IMAGE_OWNER:-env} ${IEUM_VERSION:-env}" >> "$FAKE_REMOTE/pulls.log"
        [ ! -f "$FAKE_REMOTE/fail-pull" ] || exit 1 ;;
    "compose up"*) [ ! -f "$FAKE_REMOTE/fail-up" ] || exit 1 ;;
esac
case "$*" in
    *"--format"*) echo 0.0.0 ;;
    *"--short"*) echo 0.0.0 ;;
esac
exit 0
"""

#: 가짜 curl. `-o` 로 받을 자리를 받고, URL 을 `$FAKE_REMOTE` 아래 파일로 푼다.
#: 부른 URL 을 적어 둔다 — 무엇을 받으러 갔는지가 시험의 요점이다.
FAKE_CURL = """#!/bin/sh
out=""; url=""
while [ $# -gt 0 ]; do
    case "$1" in
        -o) out="$2"; shift 2 ;;
        -*) shift ;;
        *) url="$1"; shift ;;
    esac
done
printf '%s\\n' "$url" >> "$FAKE_REMOTE/requests.log"
path="$FAKE_REMOTE/${url#https://raw.githubusercontent.com/pan889/Ieum/}"
[ -f "$path" ] || exit 22
cp "$path" "$out"
"""

#: 무작위 값을 못 만드는 openssl.
BROKEN_OPENSSL = """#!/bin/sh
exit 1
"""


def _executable(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


@pytest.fixture
def sandbox(tmp_path: Path) -> dict[str, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _executable(bin_dir / "docker", FAKE_DOCKER)
    _executable(bin_dir / "curl", FAKE_CURL)

    # 원격: 두 판을 놓는다. 새 판은 알아볼 수 있게 표시를 붙인다.
    remote = tmp_path / "remote"
    for version, mark in ((CURRENT, ""), ("9.9.9", "# 판 9.9.9 의 것\n")):
        dest = remote / f"v{version}" / "deploy" / "install"
        dest.mkdir(parents=True)
        for name in ("compose.yml", "install.sh"):
            text = (INSTALL_DIR / name).read_text(encoding="utf-8")
            (dest / name).write_text(text + mark, encoding="utf-8")

    site = tmp_path / "site"
    site.mkdir()
    return {"bin": bin_dir, "remote": remote, "site": site}


def _run(
    shell: str, sandbox: dict[str, Path], *args: str, script: str = "install.sh"
) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "PATH": f"{sandbox['bin']}{os.pathsep}{os.environ['PATH']}",
        "FAKE_REMOTE": str(sandbox["remote"]),
    }
    return subprocess.run(  # noqa: S603 - 인자가 전부 우리가 적은 것이다
        [shutil.which(shell) or shell, script, *args],
        cwd=sandbox["site"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        stdin=subprocess.DEVNULL,
    )


def _env(site: Path) -> dict[str, str]:
    pairs = {}
    for line in (site / ".env").read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.startswith("#"):
            key, _, value = line.partition("=")
            pairs[key] = value
    return pairs


@pytest.mark.parametrize("shell", SHELLS)
class TestUpgradingInPlace:
    def _install(self, shell: str, sandbox: dict[str, Path]) -> None:
        # 안내 그대로다: 스크립트를 받아 그 자리에서 돌린다.
        shutil.copy(INSTALL_DIR / "install.sh", sandbox["site"] / "install.sh")
        done = _run(shell, sandbox, "--url", "http://localhost:8080", "--yes")
        assert done.returncode == 0, done.stderr

    def test_the_upgrade_replaces_compose_and_itself(
        self, shell: str, sandbox: dict[str, Path]
    ) -> None:
        self._install(shell, sandbox)
        site = sandbox["site"]
        assert "판 9.9.9" not in (site / "compose.yml").read_text(encoding="utf-8")

        done = _run(shell, sandbox, "--version", "9.9.9", script="./install.sh")
        assert done.returncode == 0, done.stderr

        requests = (sandbox["remote"] / "requests.log").read_text(encoding="utf-8")
        assert "/v9.9.9/deploy/install/compose.yml" in requests, requests
        assert "/v9.9.9/deploy/install/install.sh" in requests, requests
        assert "판 9.9.9" in (site / "compose.yml").read_text(encoding="utf-8")
        assert "판 9.9.9" in (site / "install.sh").read_text(encoding="utf-8")
        assert os.access(site / "install.sh", os.X_OK)
        assert _env(site)["IEUM_VERSION"] == "9.9.9"

    def test_a_failed_download_leaves_the_version_alone(
        self, shell: str, sandbox: dict[str, Path]
    ) -> None:
        """받지 못했는데 `.env` 의 판만 바뀌면, 다음 `up` 이 옛 compose.yml 로
        새 이미지를 띄운다. 그리고 다시 친 판올림은 "이미 그 판이다" 로 보인다."""
        self._install(shell, sandbox)
        site = sandbox["site"]
        before = (site / "compose.yml").read_text(encoding="utf-8")

        done = _run(shell, sandbox, "--version", "8.8.8", script="./install.sh")
        assert done.returncode != 0
        assert _env(site)["IEUM_VERSION"] == CURRENT
        assert (site / "compose.yml").read_text(encoding="utf-8") == before
        assert not list(site.glob("*.new.*")), "반쪽짜리 파일이 남았다"


@pytest.mark.parametrize("shell", SHELLS)
def test_no_env_file_is_written_without_randomness(shell: str, sandbox: dict[str, Path]) -> None:
    _executable(sandbox["bin"] / "openssl", BROKEN_OPENSSL)
    shutil.copy(INSTALL_DIR / "install.sh", sandbox["site"] / "install.sh")

    done = _run(shell, sandbox, "--url", "http://localhost:8080", "--yes")

    assert done.returncode != 0, done.stdout
    assert not (sandbox["site"] / ".env").exists(), "빈 비밀로 .env 를 썼다: " + (
        sandbox["site"] / ".env"
    ).read_text(encoding="utf-8")


@pytest.mark.parametrize("shell", SHELLS)
def test_a_fresh_install_writes_full_secrets(shell: str, sandbox: dict[str, Path]) -> None:
    """위 시험이 "아무것도 안 쓰는 스크립트" 로 통과하는 것을 막는다."""
    shutil.copy(INSTALL_DIR / "install.sh", sandbox["site"] / "install.sh")
    done = _run(shell, sandbox, "--url", "http://localhost:8080", "--yes")
    assert done.returncode == 0, done.stderr

    env = _env(sandbox["site"])
    assert len(env["IEUM_SECRET_KEY"]) >= 32
    assert len(env["IEUM_DB_PASSWORD"]) >= 32
    assert len(env["IEUM_S3_SECRET_KEY"]) >= 32
    assert len(env["IEUM_S3_ACCESS_KEY"]) == 20
    assert len(env["SEED_ADMIN_PASSWORD"]) == 20
    assert stat.S_IMODE((sandbox["site"] / ".env").stat().st_mode) == 0o600


def _fresh(shell: str, sandbox: dict[str, Path], *args: str) -> subprocess.CompletedProcess[str]:
    shutil.copy(INSTALL_DIR / "install.sh", sandbox["site"] / "install.sh")
    return _run(shell, sandbox, *args, "--yes")


def _set_env(site: Path, **changes: str | None) -> None:
    """`.env` 를 사람이 고친 것처럼 만든다. `None` 이면 그 줄을 뺀다."""
    kept = [
        line
        for line in (site / ".env").read_text(encoding="utf-8").splitlines()
        if line.partition("=")[0] not in changes
    ]
    kept += [f"{key}={value}" for key, value in changes.items() if value is not None]
    (site / ".env").write_text("\n".join(kept) + "\n", encoding="utf-8")


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize(
    ("args", "hops", "bind"),
    [
        (("--url", "http://localhost:8080"), "1", "0.0.0.0"),  # noqa: S104 - 기대값이다
        (("--url", "http://ieum.corp", "--port", "80"), "1", "0.0.0.0"),  # noqa: S104
        (("--url", "http://[::1]", "--port", "80"), "1", "0.0.0.0"),  # noqa: S104
        (("--url", "https://ieum.example.com"), "2", "127.0.0.1"),
        # 사람은 80 으로 들어오는데 여는 것은 8080 이다 — 사이에 프록시가 있다.
        (("--url", "http://ieum.corp"), "2", "127.0.0.1"),
        # 프록시가 다른 기계에 있는 사람은 직접 고른다.
        (("--url", "https://ieum.example.com", "--bind", "0.0.0.0"), "2", "0.0.0.0"),  # noqa: S104
    ],
    ids=["direct", "direct-80", "direct-ipv6", "https", "http-behind-proxy", "https-other-host"],
)
def test_the_proxy_settings_follow_the_address(
    shell: str, sandbox: dict[str, Path], args: tuple[str, ...], hops: str, bind: str
) -> None:
    """nginx 앞에 프록시가 하나 더 있으면 홉은 2 이고, 포트는 이 기계에만 연다.

    홉이 1 로 남으면 모든 접속자가 그 프록시 주소 하나로 보여, IP 기준 로그인
    제한이 몇 번의 실패로 전원을 막는다. 포트가 밖으로 열려 있으면 프록시를
    건너뛰고 들어와 IP 를 꾸민다.
    """
    done = _fresh(shell, sandbox, *args)
    assert done.returncode == 0, done.stderr
    env = _env(sandbox["site"])
    assert env["IEUM_TRUSTED_PROXY_HOPS"] == hops
    assert env["IEUM_HTTP_BIND"] == bind
    # 밖으로 연 채 프록시를 믿으면 그 위험을 말한다.
    assert ("프록시를 건너뛰고" in done.stderr) == (hops == "2" and bind != "127.0.0.1")
    # 이 기계에만 열었으면, 프록시가 다른 기계에 있는 사람이 갈 길을 말한다.
    assert ("프록시가 다른 기계나" in done.stdout) == (bind == "127.0.0.1")


@pytest.mark.parametrize("shell", SHELLS)
class TestUpgradingAnInstallWithoutTheHopsLine:
    """1.2.1 이하로 깐 `.env` 에는 `IEUM_TRUSTED_PROXY_HOPS` 가 없다."""

    @pytest.mark.parametrize(
        ("url", "port", "hops"),
        [
            ("http://ieum.corp:8080", "8080", "1"),
            ('"http://ieum.corp:8080"', "8080", "1"),
            ("http://ieum.corp", "80", "1"),
            ("http://ieum.corp", "8080", "2"),
            ("https://ieum.example.com", "8080", "2"),
        ],
        ids=["direct", "direct-quoted", "direct-80", "http-behind-proxy", "https"],
    )
    def test_it_is_written_and_announced(
        self, shell: str, sandbox: dict[str, Path], url: str, port: str, hops: str
    ) -> None:
        site = sandbox["site"]
        assert _fresh(shell, sandbox).returncode == 0
        _set_env(site, IEUM_PUBLIC_URL=url, IEUM_HTTP_PORT=port, IEUM_TRUSTED_PROXY_HOPS=None)

        done = _run(shell, sandbox, "--version", "9.9.9", script="./install.sh")
        assert done.returncode == 0, done.stderr
        env = _env(site)
        assert env["IEUM_TRUSTED_PROXY_HOPS"] == hops
        assert f"IEUM_TRUSTED_PROXY_HOPS={hops}" in done.stdout
        # 주소와 묶는 자리는 안 건드린다. 프록시가 다른 기계에 있을 수 있다.
        assert env["IEUM_PUBLIC_URL"] == url
        assert env["IEUM_HTTP_BIND"] == "0.0.0.0"  # noqa: S104 - 기대값이다
        assert ("프록시를 건너뛰고" in done.stderr) == (hops == "2")
        assert stat.S_IMODE((site / ".env").stat().st_mode) == 0o600

    def test_a_value_someone_chose_is_left_alone(
        self, shell: str, sandbox: dict[str, Path]
    ) -> None:
        site = sandbox["site"]
        assert _fresh(shell, sandbox).returncode == 0
        _set_env(site, IEUM_TRUSTED_PROXY_HOPS="3")
        done = _run(shell, sandbox, "--version", "9.9.9", script="./install.sh")
        assert done.returncode == 0, done.stderr
        assert _env(site)["IEUM_TRUSTED_PROXY_HOPS"] == "3"


@pytest.mark.parametrize("shell", SHELLS)
class TestStoppingHalfway:
    @pytest.mark.parametrize("step", ["fail-pull", "fail-up"])
    def test_running_a_stopped_install_again_finishes_it(
        self, shell: str, sandbox: dict[str, Path], step: str
    ) -> None:
        site, switch = sandbox["site"], sandbox["remote"] / step
        switch.touch()
        assert _fresh(shell, sandbox, "--url", "http://localhost:8080").returncode != 0
        before = _env(site)
        switch.unlink()

        done = _run(shell, sandbox, "--url", "https://ieum.example.com", "--yes")
        assert done.returncode == 0, done.stderr
        env = _env(site)
        assert env["SEED_ADMIN_PASSWORD"] in done.stdout
        assert env["SEED_ADMIN_EMAIL"] in done.stdout
        # 고쳐 준 주소를 따르고, 그 주소에서 나오는 값도 같이 바뀐다.
        assert env["IEUM_PUBLIC_URL"] == "https://ieum.example.com"
        assert env["IEUM_TRUSTED_PROXY_HOPS"] == "2"
        assert env["IEUM_HTTP_BIND"] == "127.0.0.1"
        # 비밀은 다시 만들지 않는다.
        for key in ("IEUM_SECRET_KEY", "IEUM_DB_PASSWORD", "SEED_ADMIN_PASSWORD"):
            assert env[key] == before[key], key

        # 다 깔린 뒤에는 평소의 판올림이다 — 비밀번호를 다시 찍지 않는다.
        again = _run(shell, sandbox, "--version", "9.9.9", script="./install.sh")
        assert again.returncode == 0, again.stderr
        assert env["SEED_ADMIN_PASSWORD"] not in again.stdout

    def test_a_failed_pull_leaves_the_running_version_alone(
        self, shell: str, sandbox: dict[str, Path]
    ) -> None:
        """판만 새것으로 적힌 채 멈추면, 다음 `docker compose up` 이 없는
        이미지를 찾는다."""
        site = sandbox["site"]
        assert _fresh(shell, sandbox).returncode == 0
        before = (site / "compose.yml").read_text(encoding="utf-8")
        (sandbox["remote"] / "fail-pull").touch()

        done = _run(shell, sandbox, "--version", "9.9.9", script="./install.sh")
        assert done.returncode != 0
        assert _env(site)["IEUM_VERSION"] == CURRENT
        assert (site / "compose.yml").read_text(encoding="utf-8") == before
        assert not list(site.glob("*.old.*")), "되돌릴 사본이 남았다"
        pulls = (sandbox["remote"] / "pulls.log").read_text(encoding="utf-8").splitlines()
        assert pulls[-1] == "pan889 9.9.9", "새 판을 당겨 보지 않았다"


@pytest.mark.parametrize("shell", SHELLS)
def test_the_owner_can_change_on_upgrade(shell: str, sandbox: dict[str, Path]) -> None:
    site = sandbox["site"]
    assert _fresh(shell, sandbox).returncode == 0
    done = _run(shell, sandbox, "--version", "9.9.9", "--owner", "fork", script="./install.sh")
    assert done.returncode == 0, done.stderr
    assert _env(site)["IEUM_IMAGE_OWNER"] == "fork"
    # 다음에 안 줘도 그대로다.
    assert _run(shell, sandbox, "--version", CURRENT, script="./install.sh").returncode == 0
    assert _env(site)["IEUM_IMAGE_OWNER"] == "fork"


@pytest.mark.parametrize("shell", SHELLS)
class TestWhichComposeFileIsPlaced:
    """스크립트 옆의 compose.yml 은 **그 판의 것일 때만** 쓴다."""

    def _bundle(self, sandbox: dict[str, Path], compose: str) -> Path:
        bundle = sandbox["site"].parent / "bundle"
        bundle.mkdir()
        shutil.copy(INSTALL_DIR / "install.sh", bundle / "install.sh")
        (bundle / "compose.yml").write_text(compose, encoding="utf-8")
        return bundle

    def _install(
        self, shell: str, sandbox: dict[str, Path], bundle: Path, version: str
    ) -> tuple[str, str]:
        done = _run(
            shell, sandbox, "--version", version, "--yes", script=str(bundle / "install.sh")
        )
        assert done.returncode == 0, done.stderr
        site = sandbox["site"]
        return (
            (site / "compose.yml").read_text(encoding="utf-8"),
            (site / "install.sh").read_text(encoding="utf-8"),
        )

    def test_the_bundle_is_used_for_its_own_version(
        self, shell: str, sandbox: dict[str, Path]
    ) -> None:
        ours = (INSTALL_DIR / "compose.yml").read_text(encoding="utf-8") + "# 묶음의 것\n"
        compose, _ = self._install(shell, sandbox, self._bundle(sandbox, ours), CURRENT)
        assert "묶음의 것" in compose

    def test_another_version_comes_from_its_tag(self, shell: str, sandbox: dict[str, Path]) -> None:
        ours = (INSTALL_DIR / "compose.yml").read_text(encoding="utf-8") + "# 묶음의 것\n"
        compose, script = self._install(shell, sandbox, self._bundle(sandbox, ours), "9.9.9")
        assert "판 9.9.9" in compose
        assert "판 9.9.9" in script

    def test_somebody_elses_stack_is_not_picked_up(
        self, shell: str, sandbox: dict[str, Path]
    ) -> None:
        """홈 디렉터리에 스크립트만 받아 `--dir` 로 깔면 옆에 남의 것이 있다."""
        theirs = "services:\n  blog:\n    image: example/blog:1\n"
        compose, _ = self._install(shell, sandbox, self._bundle(sandbox, theirs), CURRENT)
        assert "example/blog" not in compose
        assert "/ieum-api:" in compose
