"""설치본이 앱과 **같은 것을 말하는가.**

`deploy/install/` 은 앱 바깥에 있는 파일 셋(compose 하나, 스크립트 하나)인데
앱의 값 몇 개를 **손으로 다시 적는다.** 버킷 이름, 올릴 수 있는 크기, 판 번호.
같은 값을 두 곳에 두면 한 곳만 갱신되는 날이 온다(conventions.md).

이 게이트가 없으면 어떻게 되는가 — 전부 **조용한** 고장이다:

- 버킷 이름이 어긋나면 nginx 가 그 경로를 모르고, 첨부 링크가 SPA 의
  `index.html` 을 200 으로 돌려준다. "업로드가 안 된다" 도 아니고
  "받은 파일이 HTML 이다" 로 나타난다.
- 프록시의 크기 상한이 앱보다 작으면, 앱이 받아 주는 크기를 프록시가 413 으로
  자른다. 앱 쪽 로그에는 아무것도 안 남는다.
- 워커의 헬스체크를 안 덮으면 api 이미지의 것(`/healthz`)을 물려받는데 워커는
  HTTP 를 안 연다. 워커는 영원히 unhealthy 이고 `up --wait` 이 멀쩡한 스택에서
  실패한다 — 실제로 그렇게 실패하는 것을 보고 이 시험을 쓴다.
"""

from __future__ import annotations

import re
import subprocess
import tomllib
from pathlib import Path
from typing import Any, ClassVar

import pytest
import yaml

from compose_files import read_compose

REPO = Path(__file__).resolve().parents[3]

INSTALL_COMPOSE = REPO / "deploy" / "install" / "compose.yml"
INSTALL_SCRIPT = REPO / "deploy" / "install" / "install.sh"
PROD_COMPOSE = REPO / "deploy" / "compose" / "prod.yml"
WEB_NGINX = REPO / "apps" / "web" / "nginx.conf"
RELEASE_WORKFLOW = REPO / ".github" / "workflows" / "release.yml"
DEV_COMPOSE = REPO / "docker-compose.yml"
CI_WORKFLOW = REPO / ".github" / "workflows" / "ci.yml"


def _compose(path: Path) -> dict[str, Any]:
    return read_compose(path)


def _size_to_bytes(text: str) -> int:
    """nginx 의 `64m` 같은 표기를 바이트로."""
    match = re.fullmatch(r"(\d+)([kmg]?)", text.strip().lower())
    assert match is not None, f"nginx 크기 표기가 아니다: {text!r}"
    return int(match.group(1)) * {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3}[match.group(2)]


class TestTheBucketNameIsWrittenTwice:
    """nginx 가 여는 경로와 앱이 쓰는 버킷이 같아야 한다.

    MinIO 는 path-style 이라 presigned URL 의 첫 칸이 곧 버킷 이름이다. 그래서
    경로를 안 고치고 넘길 수 있는 대신, **이름이 갈리면 자리가 안 열린다.**
    """

    def test_the_proxy_opens_the_bucket_the_app_uses(self) -> None:
        from ieum.config import Settings

        default_bucket = Settings.model_fields["s3_bucket"].default
        content = _compose(INSTALL_COMPOSE)["configs"]["attachments-proxy"]["content"]
        assert f"location /{default_bucket}/ " in content, (
            f"프록시가 여는 경로와 앱의 기본 버킷({default_bucket})이 다르다"
        )

    def test_the_compose_pins_that_same_bucket(self) -> None:
        from ieum.config import Settings

        env = _compose(INSTALL_COMPOSE)["x-api-env"]
        assert env["IEUM_S3_BUCKET"] == Settings.model_fields["s3_bucket"].default


class TestTheProxyIsNotNarrowerThanTheApp:
    """프록시가 앱보다 작게 받으면, 앱이 허용하는 크기가 거짓말이 된다."""

    def test_the_api_hop_takes_the_biggest_thing_the_app_accepts(self) -> None:
        from ieum.modules.wiki.portable import MAX_ARCHIVE_BYTES

        text = WEB_NGINX.read_text(encoding="utf-8")
        # `/api/` 블록 안의 값만 본다.
        block = text.split("location /api/ {", 1)[1].split("\n    }", 1)[0]
        found = re.search(r"client_max_body_size\s+(\S+);", block)
        assert found is not None, "`/api/` 에 client_max_body_size 가 없다 (기본 1MB 로 잘린다)"
        assert _size_to_bytes(found.group(1)) >= MAX_ARCHIVE_BYTES

    def test_the_storage_hop_takes_the_biggest_attachment(self) -> None:
        from ieum.core.attachments import MAX_SIZE_BYTES

        content = _compose(INSTALL_COMPOSE)["configs"]["attachments-proxy"]["content"]
        found = re.search(r"client_max_body_size\s+(\S+);", content)
        assert found is not None
        assert _size_to_bytes(found.group(1)) >= MAX_SIZE_BYTES


class TestTheSocketSurvivesTheProxy:
    """동시 편집 소켓은 **운영 이미지의 nginx 를 지나서** 붙는다.

    `collab.ts` 는 `VITE_API_BASE_URL` 이 비면 `window.location.origin` 을 쓰고,
    운영 이미지가 정확히 그 경우다. 업그레이드 헤더가 없으면 핸드셰이크가
    101 이 아닌 것으로 떨어진다 — 빼 보고 확인했다.
    """

    @pytest.mark.parametrize(
        "directive",
        ["proxy_http_version 1.1;", "proxy_set_header Upgrade $http_upgrade;"],
    )
    def test_the_upgrade_headers_are_on_the_api_hop(self, directive: str) -> None:
        text = WEB_NGINX.read_text(encoding="utf-8")
        block = text.split("location /api/ {", 1)[1].split("\n    }", 1)[0]
        assert directive in block

    def test_the_connection_header_has_a_map_behind_it(self) -> None:
        """`Connection: upgrade` 를 늘 보내면 평범한 요청까지 업그레이드로 만든다."""
        text = WEB_NGINX.read_text(encoding="utf-8")
        assert "map $http_upgrade $connection_upgrade" in text
        assert "proxy_set_header Connection $connection_upgrade;" in text


class TestTheWorkerDoesNotInheritTheWrongHealthcheck:
    @pytest.mark.parametrize("path", [INSTALL_COMPOSE, PROD_COMPOSE], ids=["install", "prod"])
    def test_the_worker_says_what_healthy_means_for_a_worker(self, path: Path) -> None:
        worker = _compose(path)["services"]["worker"]
        test = worker.get("healthcheck", {}).get("test")
        assert test is not None, "워커가 api 이미지의 HEALTHCHECK 를 물려받는다 — 늘 붉다"
        assert "--check" in test, f"arq 의 상태를 안 본다: {test}"


class TestTheWebHealthcheckUsesIPv4:
    def test_the_check_reaches_the_nginx_listener(self) -> None:
        web = _compose(INSTALL_COMPOSE)["services"]["web"]
        test = web["healthcheck"]["test"]
        assert "http://127.0.0.1/" in test[-1]


class TestTheInstallerOnlyPulls:
    """**빌드하지 않는다** 가 이 설치본의 약속이다.

    빌드 절이 하나라도 들어오면 설치한 사람마다 다른 바이트를 돌리게 되고,
    그때부터 "무엇이 돌고 있냐" 에 답할 수 없다.
    """

    def test_no_service_builds(self) -> None:
        services = _compose(INSTALL_COMPOSE)["services"]
        builders = sorted(name for name, spec in services.items() if "build" in spec)
        assert builders == []

    def test_every_ieum_image_carries_the_same_version(self) -> None:
        """판이 하나라도 고정으로 박히면 그 컨테이너만 딴 판으로 돈다."""
        services = _compose(INSTALL_COMPOSE)["services"]
        ours = {
            name: spec["image"]
            for name, spec in services.items()
            if "/ieum-" in spec.get("image", "")
        }
        assert set(ours) == {"migrate", "seed", "api", "worker", "web", "minio", "minio-init"}, (
            sorted(ours)
        )
        assert all("${IEUM_VERSION" in image for image in ours.values()), ours

    def test_only_one_port_is_published(self) -> None:
        """포트가 하나라는 것이 이 설치본이 파는 것이다 — 앞에 붙일 곳이 한 군데."""
        services = _compose(INSTALL_COMPOSE)["services"]
        publishing = {name: spec["ports"] for name, spec in services.items() if spec.get("ports")}
        assert list(publishing) == ["web"], publishing


class TestTheProdOverrideActuallyOverrides:
    """**`[]` 로는 아무것도 못 지운다.**

    compose 는 오버라이드의 배열을 밑바탕에 *덧붙인다.* 그래서
    `deploy/compose/prod.yml` 의 `volumes: []` 는 오랫동안 아무 일도 하지
    않았고, 운영 스택은 **호스트의 소스 트리를 컨테이너에 그대로 마운트한
    채** 돌았다 — 이미지가 아니라 작업 트리가 도는 셈이다. 개발용 포트도
    전부 열려 있었다: postgres 5432(`postgres:postgres`), redis 6379(인증
    없음), minio 9000·9001(`minioadmin`), mailpit 8025(오간 메일을 통째로
    보여 주는 화면), 그리고 **아무 주체로든 토큰을 찍어 주는 가짜 IdP** 9099.

    파일을 읽어서는 못 잡는다 — 잡히는 자리는 **병합 결과**다. 그래서 이
    시험은 `docker compose config` 가 내놓는 것을 본다.
    """

    #: 운영자가 반드시 주는 값. 하나라도 빠지면 `config` 가 멈춘다 — 그래서
    #: 여기에 하나를 더 요구하게 되면 이 목록도 늘어야 한다. 안 늘리면 아래
    #: `_merged` 가 **건너뛰어서** 이 클래스의 시험이 전부 조용히 빠진다.
    OPERATOR_ENV: ClassVar[dict[str, str]] = {
        "IEUM_SECRET_KEY": "x" * 32,
        "IEUM_BASE_URL": "https://ieum.example.com",
        "IEUM_S3_PUBLIC_ENDPOINT_URL": "https://files.example.com",
        "IEUM_WEB_ORIGINS": "https://ieum.example.com",
        "IEUM_DB_PASSWORD": "db-password",
        "IEUM_S3_ACCESS_KEY": "access",
        "IEUM_S3_SECRET_KEY": "secret",
        "IEUM_SMTP_HOST": "smtp.example.com",
    }

    @classmethod
    def _config(cls, **overrides: str | None) -> subprocess.CompletedProcess[str]:
        """`docker compose config` 를 부른다. 값이 `None` 이면 그 변수를 **뺀다**."""
        import os
        import shutil

        # 절대 경로로 부른다 — 시험이 PATH 를 믿지 않게 한다.
        docker = shutil.which("docker")
        if docker is None:
            pytest.skip("docker 가 없다")
        env = {**os.environ, **cls.OPERATOR_ENV}
        for key, value in overrides.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
        return subprocess.run(  # noqa: S603 - 인자가 전부 우리가 적은 상수다
            [
                docker,
                "compose",
                "-f",
                "docker-compose.yml",
                "-f",
                "deploy/compose/prod.yml",
                "config",
                "--format",
                "json",
            ],
            cwd=REPO,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )

    @classmethod
    def _merged(cls, **overrides: str | None) -> dict[str, Any]:
        import json

        done = cls._config(**overrides)
        if done.returncode != 0:
            pytest.skip(f"compose config 가 안 돈다: {done.stderr[:200]}")
        loaded = json.loads(done.stdout)
        assert isinstance(loaded, dict)
        return loaded

    def test_the_operator_values_are_enough(self) -> None:
        """위 목록이 모자라면 `_merged` 가 건너뛰고, 이 클래스가 통째로 빈다.
        건너뛰지 않고 **붉어지는** 자리를 하나 둔다."""
        done = self._config()
        assert done.returncode == 0, done.stderr[:500]

    def test_only_the_web_port_is_published(self) -> None:
        services = self._merged()["services"]
        published = {
            name: [p.get("published") for p in spec.get("ports", [])]
            for name, spec in services.items()
            if spec.get("ports")
        }
        assert published == {"web": ["80"]}, published

    def test_nothing_mounts_the_source_tree(self) -> None:
        """호스트 경로를 마운트하는 순간 그 컨테이너는 이미지가 아니다."""
        services = self._merged()["services"]
        mounted = {
            name: [v.get("source") for v in spec.get("volumes", []) if v.get("type") == "bind"]
            for name, spec in services.items()
        }
        offenders = {
            name: paths
            for name, paths in mounted.items()
            # postgres 의 초기화 스크립트만 예외다 — 읽기 전용 설정 파일이고
            # 앱 코드가 아니다.
            if name != "postgres" and paths
        }
        assert offenders == {}, offenders

    def test_the_fake_idp_is_not_in_the_production_stack(self) -> None:
        """아무 주체로든 토큰을 찍어 주는 도구다. 떠 있으면 SSO 관문이 없다."""
        assert "fake-idp" not in self._merged()["services"]

    def test_the_web_image_does_not_squat_on_an_upstream_tag(self) -> None:
        """밑바탕의 `web` 은 개발 서버라 `node:22-alpine` 을 쓴다. 여기에
        `build` 만 더하면 빌드 결과가 **그 이름으로** 태그돼, 그 뒤로 그
        태그를 쓰는 모든 빌드가 우리 nginx 이미지를 집는다."""
        image = self._merged()["services"]["web"].get("image", "")
        assert image.startswith("ieum-"), image

    @pytest.mark.parametrize(
        "leftover", ["postgres:postgres@", "minioadmin"], ids=["db", "storage"]
    )
    def test_no_development_credential_reaches_a_container(self, leftover: str) -> None:
        """포트를 닫아도 기본 자격증명은 백업 파일과 사이드카에 그대로 남는다.

        **컨테이너에 실제로 들어가는 것만 본다.** 최상위 `x-api-env` 는 YAML
        앵커의 정의일 뿐이고 `config` 출력에 그대로 찍히는데, 그것까지 세면
        개발 파일이 개발 기본값을 갖고 있다는 이유로 붉어진다.
        """
        import json

        services = self._merged()["services"]
        offenders = {
            name: [k for k, v in spec.get("environment", {}).items() if leftover in str(v)]
            for name, spec in services.items()
            if leftover in json.dumps(spec.get("environment", {}), ensure_ascii=False)
        }
        assert offenders == {}, offenders

    @pytest.mark.parametrize("missing", ["IEUM_BASE_URL", "IEUM_SMTP_HOST"])
    def test_the_operator_has_to_name_it(self, missing: str) -> None:
        """밑바탕의 기본값(`localhost:5173`, `mailpit`)으로 조용히 뜨지 않는다."""
        done = self._config(**{missing: None})
        assert done.returncode != 0
        assert missing in done.stderr

    def test_mail_goes_where_the_operator_says(self) -> None:
        """밑바탕은 `mailpit` 을 박아 둔다. 그것이 넘어오면 운영의 메일이 전부
        개발용 상자로 들어가고 아무에게도 안 간다 — 오류도 없다."""
        services = self._merged()["services"]
        for name in ("api", "worker"):
            env = services[name]["environment"]
            assert env["IEUM_SMTP_HOST"] == "smtp.example.com", (name, env["IEUM_SMTP_HOST"])
            assert env["IEUM_SMTP_PORT"] == "587"
            assert env["IEUM_SMTP_TLS"] == "true"

    def test_mail_can_be_turned_off_on_purpose(self) -> None:
        """빈 값은 "안 보낸다" 는 선택이다. 그것까지 막으면 메일 없는 설치가 못 선다."""
        services = self._merged(IEUM_SMTP_HOST="")["services"]
        assert services["api"]["environment"]["IEUM_SMTP_HOST"] == ""

    def test_the_public_addresses_are_the_operators(self) -> None:
        # `.env.example` 을 베낀 `.env` 에는 `IEUM_API_URL=http://localhost:8000` 이
        # 들어 있다. 그것이 넘어오는지까지 본다.
        services = self._merged(IEUM_API_URL="http://localhost:8000")["services"]
        for name in ("api", "worker"):
            env = services[name]["environment"]
            assert env["IEUM_BASE_URL"] == "https://ieum.example.com"
            # 비우면 앱이 IEUM_BASE_URL 을 쓴다(한 오리진). `localhost:8000` 이
            # 넘어오면 SAML 의 ACS 주소가 localhost 로 나간다.
            assert env["IEUM_API_URL"] == ""

    def test_the_known_mfa_admin_does_not_reach_a_container(self) -> None:
        """밑바탕의 2FA 시드 관리자는 비밀번호와 TOTP 시크릿이 저장소에 적혀 있다.

        `.env` 에 개발 값이 남아 있는 경우까지 본다 — 운영 오버라이드는 그것을
        변수로 받지 않고 빈 값으로 박아야 한다.
        """
        services = self._merged(
            SEED_MFA_ADMIN_EMAIL="mfa-admin@example.com",
            SEED_MFA_ADMIN_PASSWORD="seed-mfa-admin-password-1234",
            SEED_MFA_ADMIN_TOTP_SECRET="IEUMDEVSEEDTOTPSECRET234",
        )["services"]
        leaked = {
            name: {
                k: v
                for k, v in spec.get("environment", {}).items()
                if k.startswith("SEED_MFA_") and v
            }
            for name, spec in services.items()
        }
        assert all(not values for values in leaked.values()), leaked

    def test_the_first_admin_reaches_the_seed(self) -> None:
        """시드는 api 컨테이너 안에서 돌린다. 안 넘기면 관리자 없이 끝난다."""
        env = self._merged(SEED_ADMIN_EMAIL="ops@example.com", SEED_ADMIN_PASSWORD="first-key-1")[
            "services"
        ]["api"]["environment"]
        assert env["SEED_ADMIN_EMAIL"] == "ops@example.com"
        assert env["SEED_ADMIN_PASSWORD"] == "first-key-1"

    @pytest.mark.parametrize("bucket", [None, "company-files"])
    def test_the_browser_can_reach_storage(self, bucket: str | None) -> None:
        """스토리지 포트를 닫았으므로 web 이 버킷 경로를 넘겨야 한다.

        안 넘기면 올리기는 405, 받기는 index.html 이다. 경로는 앱이 쓰는 버킷
        이름과 같아야 한다 — presigned 서명에 경로가 들어간다.
        """
        merged = self._merged(IEUM_S3_BUCKET=bucket)
        mounted = {c["source"]: c["target"] for c in merged["services"]["web"]["configs"]}
        assert mounted["attachments-proxy"].startswith("/etc/nginx/ieum-extra/")
        content = merged["configs"]["attachments-proxy"]["content"]
        used = merged["services"]["api"]["environment"]["IEUM_S3_BUCKET"]
        assert used == (bucket or "ieum-attachments")
        assert f"location /{used}/ {{" in content
        assert "proxy_pass http://minio:9000;" in content
        # `$host` 는 포트를 떼서 서명이 안 맞는다.
        assert content.replace("$$", "$").count("proxy_set_header Host $http_host;") == 1

    def test_the_example_env_does_not_carry_development_values(self) -> None:
        """`.env.example` 을 베껴 비밀만 채운 운영 스택에 개발용 값이 남으면 안 된다."""
        pairs = dict(
            line.split("=", 1)
            for line in (REPO / ".env.example").read_text(encoding="utf-8").splitlines()
            if "=" in line and not line.startswith("#")
        )
        for key, value in self.OPERATOR_ENV.items():
            if key.startswith("IEUM_S3_") or key == "SEED_ADMIN_PASSWORD":
                continue
            # 운영자가 꼭 정해야 하는 것은 비어 있어야 compose 가 멈춰 세운다.
            assert not pairs.get(key), f"{key} 가 .env.example 에 채워져 있다(예: {value})"
        env = self._merged(**{**pairs, **self.OPERATOR_ENV})["services"]["api"]["environment"]
        assert env["IEUM_SMTP_PORT"] == "587"
        assert env["IEUM_SMTP_TLS"] == "true"
        assert env["IEUM_TRUSTED_PROXY_HOPS"] == "2"


class TestTheInstallBundleAsksForTheProxyCount:
    def test_it_does_not_start_on_a_guess(self) -> None:
        """1.2.1 이하로 깐 `.env` 에는 홉 줄이 없다.

        기본값을 두면 어느 쪽이든 누군가의 로그인 제한이 깨지고, 그것은 조용하다.
        """
        import os
        import shutil

        docker = shutil.which("docker")
        if docker is None:
            pytest.skip("docker 가 없다")
        env = {
            **{k: v for k, v in os.environ.items() if not k.startswith("IEUM_")},
            "IEUM_VERSION": "0.0.0",
            "IEUM_PUBLIC_URL": "http://localhost:8080",
            "IEUM_SECRET_KEY": "x" * 32,
            "IEUM_DB_PASSWORD": "db",
            "IEUM_S3_ACCESS_KEY": "access",
            "IEUM_S3_SECRET_KEY": "secret",
        }

        def config(**extra: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(  # noqa: S603 - 인자가 전부 우리가 적은 상수다
                [docker, "compose", "-f", str(INSTALL_COMPOSE), "config", "--quiet"],
                env={**env, **extra},
                capture_output=True,
                text=True,
                timeout=120,
            )

        missing = config()
        assert missing.returncode != 0
        assert "IEUM_TRUSTED_PROXY_HOPS" in missing.stderr
        assert "install.sh" in missing.stderr, "무엇을 해야 하는지 말하지 않는다"
        done = config(IEUM_TRUSTED_PROXY_HOPS="1")
        assert done.returncode == 0, done.stderr


class TestEveryInstallerSettingReachesTheApp:
    """**`.env` 에 적어 주는 값은 compose 가 넘겨야 한다.**

    `IEUM_WEBHOOK_ALLOW_PRIVATE_TARGETS` 를 install.sh 가 처음부터 `.env` 에 적어
    주고 주석으로 설명까지 했는데, compose.yml 이 그것을 컨테이너로 안 넘겼다.
    사람은 `true` 로 바꾸고 다시 띄우는데 앱은 계속 막는다 — 오류도 없다.
    """

    @staticmethod
    def _written_keys() -> set[str]:
        text = INSTALL_SCRIPT.read_text(encoding="utf-8")
        body = text.split('cat > "$env_file" <<ENV', 1)[1].split("\nENV\n", 1)[0]
        return set(re.findall(r"^([A-Z][A-Z0-9_]*)=", body, re.M))

    def test_there_are_keys_to_check(self) -> None:
        """0개를 0개와 견주면서 통과하는 것을 막는다."""
        assert {"IEUM_SECRET_KEY", "IEUM_WEBHOOK_ALLOW_PRIVATE_TARGETS"} <= self._written_keys()

    def test_every_written_key_is_read_by_the_compose_file(self) -> None:
        compose = INSTALL_COMPOSE.read_text(encoding="utf-8")
        unread = sorted(key for key in self._written_keys() if f"${{{key}" not in compose)
        assert unread == [], f".env 에 적는데 compose 가 안 읽는다: {unread}"


class TestTheWebImageIsATemplate:
    """웹 이미지의 nginx 설정은 **템플릿**이다 — API 의 이름이 배포마다 다르다.

    compose 에서는 `api`, Helm 에서는 `<fullname>-api` 다. `api:8000` 을 박아 둔
    동안 Helm 의 web 파드는 nginx 가 그 이름을 못 찾아 기동 루프에 빠졌다.
    """

    WEB_DOCKERFILE = REPO / "apps" / "web" / "Dockerfile"

    def _placeholders(self) -> set[str]:
        return set(
            re.findall(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", WEB_NGINX.read_text(encoding="utf-8"))
        )

    def test_the_image_ships_it_as_a_template(self) -> None:
        text = self.WEB_DOCKERFILE.read_text(encoding="utf-8")
        assert "apps/web/nginx.conf /etc/nginx/templates/default.conf.template" in text

    def test_only_our_variables_are_expanded(self) -> None:
        """envsubst 는 환경에 있는 이름을 다 편다. 거르지 않으면 `$http_upgrade`
        같은 nginx 변수와 이름이 같은 환경변수 하나가 설정을 갈아 버린다."""
        text = self.WEB_DOCKERFILE.read_text(encoding="utf-8")
        assert "NGINX_ENVSUBST_FILTER=^IEUM_" in text
        assert self._placeholders(), "템플릿에 펼 자리가 없다 — 이 시험이 아무것도 안 본다"
        assert all(name.startswith("IEUM_") for name in self._placeholders())

    def test_every_placeholder_has_a_default(self) -> None:
        """envsubst 는 **정의된** 이름만 편다. 기본값이 없으면 `${...}` 가 글자
        그대로 남아 nginx 가 기동을 거부한다 — compose 설치본은 이 값을 안 준다."""
        text = self.WEB_DOCKERFILE.read_text(encoding="utf-8")
        for name in self._placeholders():
            assert re.search(rf"\b{name}=\S", text), f"{name} 의 기본값이 Dockerfile 에 없다"

    def test_the_default_is_the_compose_service(self) -> None:
        """기본값이 compose 의 api 서비스여야 compose 설치본들이 그대로 돈다."""
        text = self.WEB_DOCKERFILE.read_text(encoding="utf-8")
        found = re.search(r"IEUM_API_UPSTREAM=(\S+)", text)
        assert found is not None
        host, _, port = found.group(1).partition(":")
        for path in (INSTALL_COMPOSE, DEV_COMPOSE):
            assert host in _compose(path)["services"], path
        command = _compose(INSTALL_COMPOSE)["services"][host]["command"]
        assert command[command.index("--port") + 1] == port

    def test_scim_reaches_the_api(self) -> None:
        """SCIM 은 `/scim/v2` 다(`/api/v1` 아래가 아니다). 한 포트 설치본에서 이
        자리가 없으면 IdP 의 프로비저닝 요청이 SPA 의 index.html 을 200 으로 받는다."""
        from ieum.modules.identity.scim_service import SCIM_BASE

        text = WEB_NGINX.read_text(encoding="utf-8")
        prefix = "/" + SCIM_BASE.strip("/").split("/")[0] + "/"
        assert f"location {prefix} {{" in text
        api_block = text.split("location /api/ {", 1)[1].split("\n    }", 1)[0]
        scim_block = text.split(f"location {prefix} {{", 1)[1].split("\n    }", 1)[0]
        api_pass = re.search(r"proxy_pass\s+(\S+);", api_block)
        scim_pass = re.search(r"proxy_pass\s+(\S+);", scim_block)
        assert api_pass is not None and scim_pass is not None
        assert scim_pass.group(1) == api_pass.group(1)

    @pytest.mark.parametrize("upstream", ["api:8000", "r-ieum-api:8000"])
    def test_nginx_accepts_the_rendered_config(self, upstream: str, tmp_path: Path) -> None:
        """실제 nginx 이미지의 진입점에 템플릿을 넣고 `nginx -t` 를 돌린다.

        `http_upgrade` 라는 환경변수를 일부러 넣는다 — 거르기가 빠지면 그것이
        `$http_upgrade` 자리를 갈아 버리는 것을 여기서 본다.
        """
        import shutil

        docker = shutil.which("docker")
        if docker is None:
            pytest.skip("docker 가 없다")
        image = re.search(
            r"^FROM (nginx:\S+)", self.WEB_DOCKERFILE.read_text(encoding="utf-8"), re.M
        )
        assert image is not None
        extra = tmp_path / "extra"
        extra.mkdir()
        host = upstream.partition(":")[0]
        done = subprocess.run(  # noqa: S603 - 인자가 전부 우리가 적은 상수다
            [
                docker,
                "run",
                "--rm",
                "--add-host",
                f"{host}:127.0.0.1",
                "-e",
                f"IEUM_API_UPSTREAM={upstream}",
                "-e",
                "NGINX_ENVSUBST_FILTER=^IEUM_",
                "-e",
                "http_upgrade=BROKEN",
                "-v",
                f"{WEB_NGINX}:/etc/nginx/templates/default.conf.template:ro",
                "-v",
                f"{extra}:/etc/nginx/ieum-extra:ro",
                image.group(1),
                "sh",
                "-c",
                "/docker-entrypoint.sh nginx -t && cat /etc/nginx/conf.d/default.conf",
            ],
            capture_output=True,
            text=True,
            timeout=180,
        )
        if done.returncode != 0 and "Unable to find image" in done.stderr and "pull" in done.stderr:
            pytest.skip(f"nginx 이미지를 못 받았다: {done.stderr[-200:]}")
        assert done.returncode == 0, done.stderr[-1000:]
        assert f"proxy_pass http://{upstream};" in done.stdout
        assert "$http_upgrade" in done.stdout and "BROKEN" not in done.stdout


class TestTheScriptDefaultsToADeclaredVersion:
    def test_the_fallback_version_is_one_we_have_declared(self) -> None:
        """`--version` 없이 쳤을 때 받아 오는 판. 선언한 판이어야 한다 —
        아직 안 낸 판을 기본값으로 두면 처음 깐 사람이 "없는 이미지" 를 만난다."""
        declared = tomllib.loads(
            (REPO / "apps" / "api" / "pyproject.toml").read_text(encoding="utf-8")
        )["project"]["version"]
        text = INSTALL_SCRIPT.read_text(encoding="utf-8")
        found = re.search(r'^VERSION_DEFAULT="([^"]+)"', text, re.M)
        assert found is not None
        assert found.group(1) == declared


class TestTheReadmePointsAtThisVersion:
    """**README 의 고정 URL 이 판 게이트 밖에 있었다.**

    깔아 보는 한 줄은 `raw.githubusercontent.com/.../v1.0.0/...` 처럼 태그를
    박아 부른다 — 재현 가능해서 좋은 모양인데, 판을 올릴 때 같이 안 고치면
    **새로 까는 사람은 계속 옛 판을 깐다.** 그 스크립트의 `VERSION_DEFAULT`
    가 옛 판이라 이미지까지 옛것으로 간다. 우리 화면에는 아무것도 안 나타나고,
    "최신을 깔았는데 왜 그 버그가 있냐" 로만 돌아온다.

    **README 가 둘이다** — 영어 `README.md` 와 한국어 `README.ko.md`. 같은
    한 줄을 두 파일에 적으니 판을 올릴 때 한쪽만 고치는 날이 온다. 그래서
    둘 다 본다. 본문의 판 올리기 예시(`install.sh --version X`)도 같은 판이어야
    한다 — 낡으면 그 줄을 따라 친 사람이 옛 판을 받는다.

    **설치 안내(`deploy/install/`)도 같은 한 줄과 같은 판 올리기 예시를 든다.**
    그 파일은 이 게이트 밖에 있었는데, 영어·한국어 두 벌이 되면서 판을 올릴 때
    고쳐야 할 자리가 넷이 됐다. 넷 다 본다.
    """

    READMES: ClassVar[tuple[str, ...]] = (
        "README.md",
        "README.ko.md",
        "deploy/install/README.md",
        "deploy/install/README.ko.md",
    )

    @staticmethod
    def _text(name: str) -> str:
        return (REPO / name).read_text(encoding="utf-8")

    @staticmethod
    def _pins(text: str) -> list[str]:
        return re.findall(r"raw\.githubusercontent\.com/[^/]+/[^/]+/v(\d+\.\d+\.\d+)/", text)

    @staticmethod
    def _version_flags(text: str) -> list[str]:
        return re.findall(r"install\.sh --version v?(\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?)", text)

    @pytest.mark.parametrize("name", READMES)
    def test_there_is_at_least_one_pin_to_check(self, name: str) -> None:
        """0개를 0개와 견주면서 통과하는 것을 막는다."""
        assert self._pins(self._text(name)), (
            f"{name} 에 고정 URL 이 없다 — 이 시험이 아무것도 안 본다"
        )

    @pytest.mark.parametrize("name", READMES)
    def test_every_pin_is_this_version(self, name: str) -> None:
        declared = tomllib.loads(
            (REPO / "apps" / "api" / "pyproject.toml").read_text(encoding="utf-8")
        )["project"]["version"]
        text = self._text(name)
        found = self._pins(text) + self._version_flags(text)
        assert set(found) == {declared}, (name, found)


class TestTheInstallerPullsWhatTheReleasePushes:
    """**한 방 설치의 전부가 이 한 줄에 걸려 있다.**

    릴리스 워크플로가 올리는 이미지 이름과 설치본이 당기는 이름은 서로 다른
    파일에 손으로 적혀 있다. 어긋나면 판을 내는 날에는 아무도 모르고, **처음
    깐 사람이** `denied` 나 `not found` 를 본다 — 우리 화면에는 안 나타난다.
    """

    def _release_images(self) -> set[str]:
        text = RELEASE_WORKFLOW.read_text(encoding="utf-8")
        # `ghcr.io/${{ github.repository_owner }}/ieum-api:${{ ... }}` 에서
        # 이름만 뽑는다. 판과 소유자는 양쪽 다 변수라 견줄 것이 이름이다.
        #
        # 소유자 자리에 **공백이 있다**(`${{ github.repository_owner }}`).
        # 처음에 `\S*?` 로 썼다가 하나도 못 잡았고, 아래 "둘이어야 한다"
        # 시험이 그것을 붙잡았다 — 0개를 0개와 견주면 늘 초록이다.
        return set(re.findall(r"ghcr\.io/.*?/(ieum-[a-z]+):", text))

    def _installer_images(self) -> set[str]:
        services = _compose(INSTALL_COMPOSE)["services"]
        found = set()
        for spec in services.values():
            match = re.search(r"ghcr\.io/.*?/(ieum-[a-z]+):", spec.get("image", ""))
            if match:
                found.add(match.group(1))
        return found

    def test_the_two_lists_are_the_same(self) -> None:
        assert self._release_images() == self._installer_images()

    def test_there_are_three_of_them(self) -> None:
        """0개를 0개와 견주면서 통과하는 것을 막는다."""
        assert self._release_images() == {"ieum-api", "ieum-web", "ieum-storage"}

    def test_every_image_supports_both_install_platforms(self) -> None:
        release = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
        steps = release["jobs"]["images"]["steps"]
        platforms = {step["name"]: step["with"]["platforms"] for step in steps if "name" in step}
        for image in ("api", "web", "storage"):
            assert set(platforms[image].split(",")) == {"linux/amd64", "linux/arm64"}

    def test_the_owner_is_the_same_on_both_sides(self) -> None:
        """워크플로는 `github.repository_owner`, 설치본은 기본값을 적는다.

        포크한 사람은 `--owner` 로 바꾸지만, **기본값이 우리 소유자여야**
        아무 옵션 없이 친 사람이 우리 이미지를 받는다.
        """
        script = INSTALL_SCRIPT.read_text(encoding="utf-8")
        found = re.search(r'^IMAGE_OWNER_DEFAULT="([^"]+)"', script, re.M)
        assert found is not None
        compose_text = INSTALL_COMPOSE.read_text(encoding="utf-8")
        assert f"IEUM_IMAGE_OWNER:-{found.group(1)}" in compose_text

    def test_the_release_can_run_without_pushing_a_tag(self) -> None:
        """**태그를 밀 수 없는 자리가 있다.** 이 저장소를 다루는 자동화
        환경에서 git 게이트웨이가 태그 ref 를 403 으로 거절한다(브랜치는
        통과한다). 손으로 돌리는 길이 없으면 판을 낼 때마다 사람 하나를
        반드시 거쳐야 한다.
        """
        workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
        # PyYAML 이 `on:` 을 불리언 True 로 읽는다 (YAML 1.1).
        triggers = workflow[True] if True in workflow else workflow["on"]
        assert "workflow_dispatch" in triggers
        assert "version" in triggers["workflow_dispatch"]["inputs"]

    def test_the_changelog_is_checked_before_anything_is_pushed(self) -> None:
        """**반쪽 릴리스가 남던 자리다.**

        릴리스 노트는 CHANGELOG 의 그 판 절에서 잘라 온다. 그 검사가 `notes`
        에만 있던 동안은, 절을 안 쓴 채로 돌리면 ghcr 에 이미지 두 개가 먼저
        올라간 뒤에 거기서 멈췄다 — 태그도 릴리스도 없는 이미지만 남고,
        고쳐서 다시 돌리면 **같은 태그를 다른 바이트로 덮어쓴다.**
        """
        workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
        guard_steps = " ".join(
            str(step.get("run", "")) for step in workflow["jobs"]["guard"]["steps"]
        )
        assert "release-notes.py" in guard_steps, "guard 가 CHANGELOG 절을 안 본다"
        # 그 검사가 이미지보다 **앞선다**는 것이 요점이다.
        assert workflow["jobs"]["images"]["needs"] == "guard"

    def test_a_manual_run_tags_its_commit_before_pushing_images(self, tmp_path: Path) -> None:
        """손으로 돌리다 이미지 단계에서 멈추면 이미지만 나가고 태그는 없었다.

        그 뒤 다른 커밋에서 같은 판을 돌리면 guard 가 볼 태그가 없어 지나가고,
        이미 나간 이미지를 덮어썼다. 태그 단계를 **실제로 돌려** 지금 커밋을
        붙이는지 본다(`gh` 는 가짜다).
        """
        import os

        steps = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["guard"][
            "steps"
        ]
        tagging = [i for i, step in enumerate(steps) if "/git/refs" in str(step.get("run", ""))]
        assert tagging == [len(steps) - 1], "검사가 다 끝난 뒤에 한 번 붙여야 한다"
        step = steps[-1]
        # 태그를 밀어 돌린 경우와 같은 커밋에서 다시 돌리는 경우는 이미 있다.
        checked = next(s for s in steps if s.get("id") == "existing")
        assert step["if"] == "steps.existing.outputs.tagged == ''"
        assert 'echo "tagged=$tagged" >> "$GITHUB_OUTPUT"' in checked["run"]

        log = tmp_path / "gh.log"
        for name, body in (
            ("gh", f"printf '%s\\n' \"$@\" > '{log}'"),
            ("git", "echo abc123"),
        ):
            fake = tmp_path / name
            fake.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
            fake.chmod(0o755)
        done = subprocess.run(  # noqa: S603 - 인자가 전부 우리가 적은 것이다
            ["/bin/bash", "-c", step["run"]],
            env={
                "PATH": f"{tmp_path}{os.pathsep}/usr/bin{os.pathsep}/bin",
                "GITHUB_REPOSITORY": "owner/repo",
                "RELEASE_TAG": "v9.9.9",
            },
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert done.returncode == 0, done.stderr
        sent = log.read_text(encoding="utf-8").splitlines()
        assert "repos/owner/repo/git/refs" in sent
        assert "ref=refs/tags/v9.9.9" in sent
        assert "sha=abc123" in sent

    def test_the_notes_use_the_same_extractor(self) -> None:
        """규칙이 두 벌이면 한쪽만 고쳐지는 날이 온다."""
        workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
        notes_steps = " ".join(
            str(step.get("run", "")) for step in workflow["jobs"]["notes"]["steps"]
        )
        assert "release-notes.py" in notes_steps

    def test_the_release_names_itself_from_the_guard_not_the_ref(self) -> None:
        """손으로 돌리면 `github.ref_name` 은 `main` 이다. 그것을 제목으로
        쓰면 릴리스가 `main` 이라는 이름으로 나가고 태그는 안 붙는다."""
        workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
        release_step = workflow["jobs"]["notes"]["steps"][-1]["with"]
        assert release_step["tag_name"] == "${{ needs.guard.outputs.tag }}"
        assert release_step["name"] == "${{ needs.guard.outputs.tag }}"


class TestTheStorageImageComesFromSomewhereWeCanActuallyPull:
    """스토리지는 우리가 빌드한 같은 Dockerfile 을 개발·CI·릴리스에서 쓴다."""

    @staticmethod
    def _images(path: Path) -> dict[str, str]:
        services = _compose(path)["services"]
        return {name: services[name]["image"] for name in ("minio", "minio-init")}

    @pytest.mark.parametrize("path", [DEV_COMPOSE, INSTALL_COMPOSE], ids=["dev", "install"])
    def test_the_storage_image_is_ours(self, path: Path) -> None:
        found = self._images(path)
        assert set(found) == {"minio", "minio-init"}
        if path == DEV_COMPOSE:
            assert set(found.values()) == {"ieum-storage:dev"}
            build = _compose(path)["services"]["minio"]["build"]
            assert build["dockerfile"] == "deploy/minio/Dockerfile"
        else:
            assert all("/ieum-storage:${IEUM_VERSION" in image for image in found.values())

    def test_the_installer_and_the_dev_stack_agree(self) -> None:
        """둘이 갈라지면 **까는 사람 쪽만** 깨지고 우리는 모른다."""
        for images in (self._images(DEV_COMPOSE), self._images(INSTALL_COMPOSE)):
            assert images["minio"] == images["minio-init"]

    def test_ci_starts_the_same_image(self) -> None:
        """CI 도 개발 스택의 Dockerfile 을 빌드해서 실제로 실행한다."""
        workflow = CI_WORKFLOW.read_text(encoding="utf-8")
        assert "docker build -t ieum-storage:ci -f deploy/minio/Dockerfile ." in workflow
        assert "ieum-storage:ci server /data" in workflow
