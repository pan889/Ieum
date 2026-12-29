"""identity 통합 테스트. 라우터·의존성·권한 배선까지 함께 본다.

auth.md 7절의 "테스트 필수 항목"을 여기서 고정한다.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import timedelta
from typing import Any, ClassVar
from uuid import UUID, uuid4

import httpx
import pyotp
import pytest

from ieum.config import Settings
from ieum.core.time import utcnow

pytestmark = pytest.mark.integration

BASE = "/api/v1"
ADMIN_EMAIL = "admin@example.com"
ADMIN_PASSWORD = "seed-admin-password-1234"
#: 초대받아 만든 임시 계정의 비밀번호. 테스트 전용이다.
INVITED_PASSWORD = "nobody-password-1234"


async def _login(client: httpx.AsyncClient) -> dict[str, Any]:
    r = await client.post(
        f"{BASE}/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}
    )
    assert r.status_code == 200, r.text
    return dict(r.json())


def _auth(tokens: dict[str, Any]) -> dict[str, str]:
    return {"Authorization": f"Bearer {tokens['access_token']}"}


async def _enroll_totp(client: httpx.AsyncClient, headers: dict[str, str]) -> str:
    r = await client.post(f"{BASE}/auth/mfa/totp/enroll", headers=headers)
    assert r.status_code == 200, r.text
    body = r.json()
    confirm = await client.post(
        f"{BASE}/auth/mfa/totp/{body['credential_id']}/confirm",
        headers=headers,
        json={"code": pyotp.TOTP(body["secret"]).now()},
    )
    assert confirm.status_code == 204, confirm.text
    return str(body["secret"])


class TestLogin:
    async def test_success(self, app_client: httpx.AsyncClient) -> None:
        client = app_client
        tokens = await _login(client)
        assert tokens["access_token"] and tokens["refresh_token"]
        assert tokens["expires_in"] == 900

    async def test_wrong_password_and_unknown_user_are_indistinguishable(
        self, app_client: httpx.AsyncClient
    ) -> None:
        """사용자 열거 방지: 두 경우의 응답이 같아야 한다 (auth.md 2절)."""
        client = app_client
        bad_password = await client.post(
            f"{BASE}/auth/login", json={"email": ADMIN_EMAIL, "password": "wrong-password"}
        )
        unknown = await client.post(
            f"{BASE}/auth/login",
            json={"email": "nobody@example.com", "password": "wrong-password"},
        )
        assert bad_password.status_code == unknown.status_code == 401
        assert bad_password.json()["error"]["code"] == unknown.json()["error"]["code"]
        assert bad_password.json()["error"]["message"] == unknown.json()["error"]["message"]

    async def test_error_body_shape(self, app_client: httpx.AsyncClient) -> None:
        """에러 포맷은 계약이다 (CLAUDE.md 8절)."""
        client = app_client
        r = await client.post(
            f"{BASE}/auth/login", json={"email": ADMIN_EMAIL, "password": "nope-nope-nope"}
        )
        error = r.json()["error"]
        assert set(error) == {"code", "message", "details", "trace_id"}
        assert error["trace_id"]
        # 설계 주석이 응답으로 새면 안 된다.
        assert "\n" not in error["message"]


class TestAccessControl:
    async def test_no_token_rejected(self, app_client: httpx.AsyncClient) -> None:
        client = app_client
        assert (await client.get(f"{BASE}/auth/me")).status_code == 401

    async def test_garbage_token_rejected(self, app_client: httpx.AsyncClient) -> None:
        client = app_client
        r = await client.get(f"{BASE}/auth/me", headers={"Authorization": "Bearer nope"})
        assert r.status_code == 401

    async def test_revoked_session_is_immediately_dead(self, app_client: httpx.AsyncClient) -> None:
        """즉시 무효화가 되는지 — JWT 를 세션으로 쓰지 않는 이유다."""
        client = app_client
        headers = _auth(await _login(client))
        assert (await client.get(f"{BASE}/auth/me", headers=headers)).status_code == 200
        assert (await client.delete(f"{BASE}/auth/sessions", headers=headers)).status_code == 204
        assert (await client.get(f"{BASE}/auth/me", headers=headers)).status_code == 401


class TestRefreshRotation:
    async def test_rotation_issues_new_tokens(self, app_client: httpx.AsyncClient) -> None:
        client = app_client
        tokens = await _login(client)
        r = await client.post(
            f"{BASE}/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
        )
        assert r.status_code == 200
        assert r.json()["refresh_token"] != tokens["refresh_token"]

    async def test_reuse_revokes_entire_family(self, app_client: httpx.AsyncClient) -> None:
        """재사용 감지 시 계열 전체 폐기 (auth.md 7절 필수 항목)."""
        client = app_client
        tokens = await _login(client)
        first = tokens["refresh_token"]

        rotated = await client.post(f"{BASE}/auth/refresh", json={"refresh_token": first})
        assert rotated.status_code == 200
        new_token = rotated.json()["refresh_token"]

        # 이미 쓴 토큰을 다시 쓰면 탈취로 간주한다.
        replay = await client.post(f"{BASE}/auth/refresh", json={"refresh_token": first})
        assert replay.status_code == 401

        # 정상 사용자의 새 토큰도 함께 죽는다 — 그게 의도다.
        after = await client.post(f"{BASE}/auth/refresh", json={"refresh_token": new_token})
        assert after.status_code == 401


class TestMFA:
    async def test_enrollment_and_gate(self, app_client: httpx.AsyncClient) -> None:
        client = app_client
        headers = _auth(await _login(client))
        secret = await _enroll_totp(client, headers)

        # 등록 후 재로그인하면 MFA 게이트가 걸린다.
        pending = await _login(client)
        assert pending["mfa_required"] is True
        pending_headers = _auth(pending)

        blocked = await client.get(f"{BASE}/auth/me", headers=pending_headers)
        assert blocked.status_code == 403
        assert blocked.json()["error"]["code"] == "auth.mfa_required"

        # 등록 확인에 쓴 코드와 같은 스텝이면 재사용 방지에 걸린다(의도된 동작).
        # 다음 스텝의 코드로 검증한다 — 허용 범위 ±1 안이라 받아들여진다.
        next_step_code = pyotp.TOTP(secret).at(utcnow() + timedelta(seconds=30))
        verified = await client.post(
            f"{BASE}/auth/mfa/verify",
            headers=pending_headers,
            json={"code": next_step_code},
        )
        assert verified.status_code == 204
        assert (await client.get(f"{BASE}/auth/me", headers=pending_headers)).status_code == 200

    async def test_wrong_confirm_code_rejected(self, app_client: httpx.AsyncClient) -> None:
        client = app_client
        headers = _auth(await _login(client))
        r = await client.post(f"{BASE}/auth/mfa/totp/enroll", headers=headers)
        credential_id = r.json()["credential_id"]
        bad = await client.post(
            f"{BASE}/auth/mfa/totp/{credential_id}/confirm",
            headers=headers,
            json={"code": "000000"},
        )
        assert bad.status_code == 422
        assert bad.json()["error"]["code"] == "auth.mfa_invalid_code"


class TestMFABypassRegression:
    """MFA 미완료 세션에서 2FA 를 우회할 수 있었던 구멍의 회귀 테스트.

    비밀번호만 아는 공격자가 (a) 백업 코드를 재발급받거나
    (b) 자기 인증기를 새로 등록해서 2FA 를 그대로 통과할 수 있었다.
    강제 등록 흐름을 지원하려고 두 엔드포인트를 미완료 세션에 열어둔 탓이다.
    """

    async def test_pending_session_cannot_reissue_backup_codes(
        self, app_client: httpx.AsyncClient
    ) -> None:
        client = app_client
        headers = _auth(await _login(client))
        await _enroll_totp(client, headers)

        pending = _auth(await _login(client))
        r = await client.post(f"{BASE}/auth/mfa/backup-codes", headers=pending)
        assert r.status_code == 403
        assert r.json()["error"]["code"] == "auth.mfa_required"

    async def test_pending_session_cannot_enroll_another_authenticator(
        self, app_client: httpx.AsyncClient
    ) -> None:
        client = app_client
        headers = _auth(await _login(client))
        await _enroll_totp(client, headers)

        pending = _auth(await _login(client))
        r = await client.post(f"{BASE}/auth/mfa/totp/enroll", headers=pending)
        assert r.status_code == 403

    async def test_forced_enrollment_still_works_without_existing_mfa(
        self, app_client: httpx.AsyncClient
    ) -> None:
        """구멍을 막느라 강제 등록 흐름까지 막으면 안 된다."""
        client = app_client
        headers = _auth(await _login(client))
        r = await client.post(f"{BASE}/auth/mfa/totp/enroll", headers=headers)
        assert r.status_code == 200


class TestBackupCodes:
    async def test_single_use(self, app_client: httpx.AsyncClient) -> None:
        client = app_client
        headers = _auth(await _login(client))
        await _enroll_totp(client, headers)
        codes = (await client.post(f"{BASE}/auth/mfa/backup-codes", headers=headers)).json()[
            "codes"
        ]
        assert len(codes) == 10

        pending = _auth(await _login(client))
        first = await client.post(
            f"{BASE}/auth/mfa/verify", headers=pending, json={"code": codes[0]}
        )
        assert first.status_code == 204

        again = await client.post(
            f"{BASE}/auth/mfa/verify", headers=pending, json={"code": codes[0]}
        )
        assert again.status_code == 422


class TestApiTokens:
    """PAT. 발급 시 한 번만 보이고, step-up 은 통과할 수 없다."""

    async def _mfa_headers(self, client: httpx.AsyncClient) -> dict[str, str]:
        tokens = await _login(client)
        headers = _auth(tokens)
        await _enroll_totp(client, headers)
        return headers

    async def test_issue_shows_the_secret_once(self, app_client: httpx.AsyncClient) -> None:
        headers = await self._mfa_headers(app_client)
        created = await app_client.post(
            f"{BASE}/tokens",
            json={"name": "ci", "scopes": ["identity.user.view"]},
            headers=headers,
        )
        assert created.status_code == 201, created.text
        body = created.json()
        assert body["secret"].startswith("ieum_pat_")

        listed = await app_client.get(f"{BASE}/tokens", headers=headers)
        assert listed.status_code == 200, listed.text
        # 목록에는 평문이 없다. 해시만 저장하므로 다시 볼 방법이 없어야 한다.
        assert "secret" not in listed.text
        assert [t["name"] for t in listed.json()] == ["ci"]

    async def test_token_authenticates_within_its_scopes(
        self, app_client: httpx.AsyncClient
    ) -> None:
        headers = await self._mfa_headers(app_client)
        secret = (
            await app_client.post(
                f"{BASE}/tokens",
                json={"name": "reader", "scopes": ["identity.user.view"]},
                headers=headers,
            )
        ).json()["secret"]
        token_headers = {"Authorization": f"Bearer {secret}"}

        allowed = await app_client.get(f"{BASE}/users", headers=token_headers)
        assert allowed.status_code == 200, allowed.text

    async def test_token_cannot_use_permissions_outside_its_scopes(
        self, app_client: httpx.AsyncClient
    ) -> None:
        """사용자 권한이 넓어도 토큰은 발급 시 고른 것만 쓴다."""
        headers = await self._mfa_headers(app_client)
        secret = (
            await app_client.post(
                f"{BASE}/tokens",
                json={"name": "narrow", "scopes": ["org.project.view"]},
                headers=headers,
            )
        ).json()["secret"]
        token_headers = {"Authorization": f"Bearer {secret}"}

        denied = await app_client.get(f"{BASE}/users", headers=token_headers)
        assert denied.status_code == 403, denied.text

    async def test_lists_and_search_stay_within_the_scopes_too(
        self, app_client: httpx.AsyncClient
    ) -> None:
        """목록은 검사가 아니라 필터로 거른다. 그 길에서 스코프를 빼먹으면
        단건은 403 인데 목록·검색에는 제목이 그대로 나온다."""
        headers = await self._mfa_headers(app_client)
        project = await app_client.post(
            f"{BASE}/projects", json={"key": "SECR", "name": "Secret"}, headers=headers
        )
        assert project.status_code == 201, project.text

        async def seen_with(*scopes: str) -> list[str]:
            issued = await app_client.post(
                f"{BASE}/tokens", json={"name": "t", "scopes": list(scopes)}, headers=headers
            )
            assert issued.status_code == 201, issued.text
            listed = await app_client.get(
                f"{BASE}/projects",
                headers={"Authorization": f"Bearer {issued.json()['secret']}"},
            )
            assert listed.status_code == 200, listed.text
            return [p["key"] for p in listed.json()["items"]]

        assert "SECR" in await seen_with("org.project.view")
        assert await seen_with("identity.user.view") == []

    async def test_a_read_only_token_shows_when_it_was_last_used(
        self, app_client: httpx.AsyncClient
    ) -> None:
        """읽기 라우트는 커밋하지 않는다. 거기에 맡기면 날마다 쓰는 토큰이
        "쓴 적 없음" 으로 보이고, 사람은 그걸 지운다."""
        headers = await self._mfa_headers(app_client)
        issued = await app_client.post(
            f"{BASE}/tokens",
            json={"name": "reader", "scopes": ["identity.user.view"]},
            headers=headers,
        )
        used = await app_client.get(
            f"{BASE}/users", headers={"Authorization": f"Bearer {issued.json()['secret']}"}
        )
        assert used.status_code == 200, used.text

        listed = (await app_client.get(f"{BASE}/tokens", headers=headers)).json()
        assert [t["last_used_at"] is not None for t in listed] == [True]

    async def test_token_cannot_issue_another_token(self, app_client: httpx.AsyncClient) -> None:
        """step-up 은 '사람이 방금 MFA 를 통과했다' 는 뜻이다. 토큰은 못 한다.

        막지 않으면 새어 나간 토큰 하나가 토큰을 무한히 찍어낸다.
        """
        headers = await self._mfa_headers(app_client)
        secret = (
            await app_client.post(
                f"{BASE}/tokens",
                json={"name": "seed", "scopes": ["identity.token.issue"]},
                headers=headers,
            )
        ).json()["secret"]

        again = await app_client.post(
            f"{BASE}/tokens",
            json={"name": "child", "scopes": ["identity.user.view"]},
            headers={"Authorization": f"Bearer {secret}"},
        )
        assert again.status_code == 403, again.text
        assert again.json()["error"]["code"] == "auth.step_up_not_available_for_token"

    async def test_revoked_token_stops_working(self, app_client: httpx.AsyncClient) -> None:
        headers = await self._mfa_headers(app_client)
        issued = (
            await app_client.post(
                f"{BASE}/tokens",
                json={"name": "temp", "scopes": ["identity.user.view"]},
                headers=headers,
            )
        ).json()
        token_headers = {"Authorization": f"Bearer {issued['secret']}"}
        assert (await app_client.get(f"{BASE}/users", headers=token_headers)).status_code == 200

        revoked = await app_client.delete(f"{BASE}/tokens/{issued['token']['id']}", headers=headers)
        assert revoked.status_code == 204, revoked.text
        # 세션과 같은 원칙이다: 폐기는 즉시 반영된다.
        assert (await app_client.get(f"{BASE}/users", headers=token_headers)).status_code == 401

    async def test_rejects_unknown_scopes(self, app_client: httpx.AsyncClient) -> None:
        """오타 난 스코프를 통과시키면 아무것도 못 하는 토큰이 조용히 생긴다."""
        headers = await self._mfa_headers(app_client)
        r = await app_client.post(
            f"{BASE}/tokens",
            json={"name": "typo", "scopes": ["identity.user.veiw"]},
            headers=headers,
        )
        assert r.status_code == 422, r.text
        assert r.json()["error"]["code"] == "identity.unknown_scope"

    async def test_issuing_requires_enrolled_mfa(self, app_client: httpx.AsyncClient) -> None:
        """2FA 를 등록하지 않은 계정은 토큰을 못 만든다.

        PAT 은 만료 없는 무기명 자격증명이라 비밀번호 하나로 발급되면 안 된다.

        예전에는 `identity.token_requires_mfa` 로 여기서만 따로 막았다 —
        step-up 이 MFA 없는 계정을 그냥 통과시켰기 때문이다. 이제 step-up
        자체가 실제 통과 여부를 보므로 권한 검사에서 먼저 걸린다. 발급 쪽
        확인은 두 번째 방어선으로 남겨 둔다(서비스 테스트가 본다).
        """
        headers = _auth(await _login(app_client))
        r = await app_client.post(
            f"{BASE}/tokens",
            json={"name": "no-mfa", "scopes": ["identity.user.view"]},
            headers=headers,
        )
        assert r.status_code == 403, r.text
        assert r.json()["error"]["code"] == "auth.step_up_requires_mfa"


class TestProfile:
    """언어 설정은 서버가 기억한다.

    브라우저에만 두면 두 가지가 조용히 깨진다: 다른 기기에서 다시 영어로
    열리고, 알림 메일이 옛 언어로 나간다 — 서버는 `user.locale` 로 렌더한다
    (i18n.md 3절).
    """

    async def test_locale_survives_a_new_login(self, app_client: httpx.AsyncClient) -> None:
        headers = _auth(await _login(app_client))
        changed = await app_client.patch(f"{BASE}/users/me", json={"locale": "ko"}, headers=headers)
        assert changed.status_code == 200, changed.text
        assert changed.json()["locale"] == "ko"

        # 새 세션 — 브라우저가 기억하는 것이 아무것도 없는 상태다.
        fresh = _auth(await _login(app_client))
        me = await app_client.get(f"{BASE}/auth/me", headers=fresh)
        assert me.json()["locale"] == "ko"

        back = await app_client.patch(f"{BASE}/users/me", json={"locale": "en"}, headers=fresh)
        assert back.json()["locale"] == "en"

    async def test_unknown_locale_is_refused(self, app_client: httpx.AsyncClient) -> None:
        """카탈로그가 없는 언어를 저장하면 그 사용자는 영어로 폴백된 화면을
        보면서 설정만 다른 값을 가진다. 거절하는 편이 정직하다."""
        headers = _auth(await _login(app_client))
        r = await app_client.patch(f"{BASE}/users/me", json={"locale": "fr"}, headers=headers)
        assert r.status_code == 422, r.text
        body = r.json()["error"]
        assert body["code"] == "identity.unsupported_locale"
        # 무엇을 고를 수 있는지 함께 말해 준다.
        assert "en" in body["details"]["supported"]

    async def test_only_what_was_sent_changes(self, app_client: httpx.AsyncClient) -> None:
        """시간대를 바꾸는 길이 없어 달력·검색·다이제스트가 모두 UTC 였다."""
        headers = _auth(await _login(app_client))

        async def patch(body: dict[str, str]) -> tuple[str, str]:
            r = await app_client.patch(f"{BASE}/users/me", json=body, headers=headers)
            assert r.status_code == 200, r.text
            return r.json()["locale"], r.json()["timezone"]

        assert await patch({"locale": "ko"}) == ("ko", "UTC")
        assert await patch({"timezone": "Asia/Seoul"}) == ("ko", "Asia/Seoul")
        assert await patch({"locale": "en"}) == ("en", "Asia/Seoul")
        assert await patch({}) == ("en", "Asia/Seoul")

        me = await app_client.get(f"{BASE}/auth/me", headers=_auth(await _login(app_client)))
        assert me.json()["timezone"] == "Asia/Seoul"

    @pytest.mark.parametrize("name", ["Asia/Nowhere", "Asia", "../x", "", "localtime"])
    async def test_a_made_up_time_zone_is_refused(
        self, app_client: httpx.AsyncClient, name: str
    ) -> None:
        """읽는 쪽은 모르는 이름을 UTC 로 본다. 저장해 버리면 설정은 다른 값인데
        시각은 UTC 인 상태가 조용히 이어진다. 초대할 때도 같은 문을 지난다."""
        headers = _auth(await _login(app_client))
        await _enroll_totp(app_client, headers)
        for r in (
            await app_client.patch(f"{BASE}/users/me", json={"timezone": name}, headers=headers),
            await app_client.post(
                f"{BASE}/users/invite",
                json={"email": "z@example.com", "display_name": "Z", "timezone": name},
                headers=headers,
            ),
        ):
            assert r.status_code == 422, r.text
            assert r.json()["error"]["code"] == "identity.unknown_timezone"
        me = await app_client.get(f"{BASE}/auth/me", headers=headers)
        assert me.json()["timezone"] == "UTC"

    async def test_requires_authentication(self, app_client: httpx.AsyncClient) -> None:
        r = await app_client.patch(f"{BASE}/users/me", json={"locale": "ko"})
        assert r.status_code == 401


class TestLoginFailureIsRecorded:
    """실패한 로그인은 트랜잭션 밖으로 살아남아야 한다.

    실패 경로는 예외를 던지고, 그러면 요청 세션이 롤백된다. 커밋하지 않으면
    감사 기록도 시도 기록도 함께 사라진다 — 감사 로그에 실패가 안 남고,
    실패 횟수를 못 세니 **무차별 대입 제한이 통째로 동작하지 않는다**.
    """

    async def test_the_rate_limiter_actually_fires(
        self, app_client: httpx.AsyncClient, settings: Settings
    ) -> None:
        email = f"bruteforce-{uuid4().hex[:10]}@example.com"
        limit = settings.login_max_attempts
        codes = []
        for _ in range(limit + 2):
            r = await app_client.post(
                f"{BASE}/auth/login", json={"email": email, "password": "wrong-password-1234"}
            )
            codes.append(r.status_code)
        # 잠그지 않고 지연시킨다. 상한을 넘긴 뒤에는 429 가 나와야 한다.
        assert 429 in codes, codes

    async def test_the_failure_lands_in_the_audit_log(self, app_client: httpx.AsyncClient) -> None:
        email = f"ghost-{uuid4().hex[:10]}@example.com"
        await app_client.post(
            f"{BASE}/auth/login", json={"email": email, "password": "wrong-password-1234"}
        )

        headers = _auth(await _login(app_client))
        rows = (
            await app_client.get(f"{BASE}/audit?action=auth.login.failed", headers=headers)
        ).json()["items"]
        assert any(r["metadata"].get("email") == email for r in rows), rows


class TestMFAAttemptLimitOverHttp:
    """2FA 실패 제한은 **실패 기록이 커밋돼야** 돈다. 라우터가 실패 경로에서도
    커밋하는지까지 함께 본다 — 롤백되면 실패가 세어지지 않는다."""

    async def test_wrong_codes_end_in_429(
        self, app_client: httpx.AsyncClient, settings: Settings
    ) -> None:
        client = app_client
        secret = await _enroll_totp(client, _auth(await _login(client)))
        pending = _auth(await _login(client))

        for _ in range(settings.mfa_max_attempts):
            bad = await client.post(
                f"{BASE}/auth/mfa/verify", headers=pending, json={"code": "000000"}
            )
            assert bad.status_code == 422, bad.text

        right = pyotp.TOTP(secret).at(utcnow() + timedelta(seconds=30))
        limited = await client.post(
            f"{BASE}/auth/mfa/verify", headers=pending, json={"code": right}
        )
        assert limited.status_code == 429, limited.text
        assert limited.json()["error"]["code"] == "common.rate_limited"
        # 맞는 코드였어도 세션은 열리지 않았다.
        assert (await client.get(f"{BASE}/auth/me", headers=pending)).status_code == 403


class TestLimitsHoldUnderConcurrency:
    """세고 나서 적는 제한은 **동시에 보내면** 뚫린다.

    전부 "아직 상한 전" 을 읽고 함께 통과했다. 1회용 코드도 같은 이유로 여러
    세션을 열었다.
    """

    async def test_wrong_mfa_codes_sent_at_once_stop_at_the_limit(
        self, app_client: httpx.AsyncClient, settings: Settings
    ) -> None:
        await _enroll_totp(app_client, _auth(await _login(app_client)))
        pending = _auth(await _login(app_client))
        found = await asyncio.gather(
            *(
                app_client.post(
                    f"{BASE}/auth/mfa/verify", headers=pending, json={"code": f"{i:06d}"}
                )
                for i in range(settings.mfa_max_attempts * 4)
            )
        )
        assert Counter(r.status_code for r in found)[422] == settings.mfa_max_attempts

    async def test_one_code_opens_one_session(self, app_client: httpx.AsyncClient) -> None:
        opened = _auth(await _login(app_client))
        secret = await _enroll_totp(app_client, opened)
        codes = (await app_client.post(f"{BASE}/auth/mfa/backup-codes", headers=opened)).json()

        # 등록 때 쓴 스텝보다 뒤의 코드라야 통한다.
        totp = pyotp.TOTP(secret).at(utcnow() + timedelta(seconds=30))
        for code in (totp, codes["codes"][0]):
            waiting = [_auth(await _login(app_client)) for _ in range(4)]
            found = await asyncio.gather(
                *(
                    app_client.post(f"{BASE}/auth/mfa/verify", headers=h, json={"code": code})
                    for h in waiting
                )
            )
            assert Counter(r.status_code for r in found)[204] == 1

    @pytest.mark.parametrize("email", [ADMIN_EMAIL, "nobody@example.com"])
    async def test_wrong_passwords_sent_at_once_stop_at_the_limit(
        self, app_client: httpx.AsyncClient, settings: Settings, email: str
    ) -> None:
        """없는 계정도 똑같이 줄을 선다. 다르면 그 차이로 가입 여부가 샌다."""
        found = await asyncio.gather(
            *(
                app_client.post(
                    f"{BASE}/auth/login", json={"email": email, "password": f"wrong-{i}"}
                )
                for i in range(settings.login_max_attempts * 3)
            )
        )
        assert Counter(r.status_code for r in found)[401] == settings.login_max_attempts


class TestForwardedFor:
    """`X-Forwarded-For` 의 **왼쪽은 클라이언트가 쓴 값**이다.

    nginx 는 들어온 헤더 뒤에 자기가 본 주소를 붙일 뿐이다. 첫 항목을 믿으면
    요청마다 다른 주소를 적어 보내는 것만으로 IP 기준 제한이 풀린다.
    """

    async def test_a_forged_first_entry_does_not_dodge_the_limit(
        self, app_client: httpx.AsyncClient, settings: Settings
    ) -> None:
        codes = []
        for i in range(settings.login_max_attempts + 1):
            r = await app_client.post(
                f"{BASE}/auth/login",
                json={"email": f"spray-{i}-{uuid4().hex[:6]}@example.com", "password": "x" * 12},
                # 앞은 공격자가 지어낸 값, 끝은 우리 nginx 가 붙인 실제 주소.
                headers={"X-Forwarded-For": f"198.51.100.{i + 1}, 192.0.2.10"},
            )
            codes.append(r.status_code)
        assert codes[-1] == 429, codes

    async def test_moving_around_inside_one_ipv6_network_does_not_dodge_it(
        self, app_client: httpx.AsyncClient, settings: Settings
    ) -> None:
        """회선 하나가 /64 를 통째로 받는다. 주소마다 세면 한 대가 요청마다 새
        주소를 써서 한 번도 안 막힌다."""
        codes = [
            (
                await app_client.post(
                    f"{BASE}/auth/login",
                    json={"email": ADMIN_EMAIL, "password": "wrong-password"},
                    headers={"X-Forwarded-For": f"2001:db8:1:1::{i + 1:x}"},
                )
            ).status_code
            for i in range(settings.login_max_attempts + 1)
        ]
        assert codes == [401] * settings.login_max_attempts + [429]

        # 옆 회선은 상관없다.
        elsewhere = await app_client.post(
            f"{BASE}/auth/login",
            json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD},
            headers={"X-Forwarded-For": "2001:db8:1:2::1"},
        )
        assert elsewhere.status_code == 200, elsewhere.text

    async def test_the_audit_log_records_the_proxied_address(
        self, app_client: httpx.AsyncClient
    ) -> None:
        email = f"where-{uuid4().hex[:10]}@example.com"
        await app_client.post(
            f"{BASE}/auth/login",
            json={"email": email, "password": "wrong-password-1234"},
            headers={"X-Forwarded-For": "6.6.6.6, 192.0.2.44"},
        )
        headers = _auth(await _login(app_client))
        rows = (
            await app_client.get(f"{BASE}/audit?action=auth.login.failed", headers=headers)
        ).json()["items"]
        mine = [r for r in rows if r["metadata"].get("email") == email]
        assert [r["ip"] for r in mine] == ["192.0.2.44"]


class TestClientAddress:
    """`client_ip` 자체. 신뢰할 프록시 수만큼 오른쪽에서 들어간 항목을 쓴다."""

    @staticmethod
    def _ip(settings: Settings, hops: int, *forwarded: str) -> str | None:
        from starlette.requests import Request

        from ieum.core.deps import client_ip

        request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/",
                "headers": [(b"x-forwarded-for", line.encode()) for line in forwarded],
                "client": ("10.9.9.9", 4242),
            }
        )
        return client_ip(request, settings.model_copy(update={"trusted_proxy_hops": hops}))

    def test_one_hop_takes_the_last_entry(self, settings: Settings) -> None:
        assert self._ip(settings, 1, "1.1.1.1, 2.2.2.2, 3.3.3.3") == "3.3.3.3"

    def test_two_hops_take_the_second_from_the_right(self, settings: Settings) -> None:
        assert self._ip(settings, 2, "1.1.1.1, 2.2.2.2, 3.3.3.3") == "2.2.2.2"

    def test_zero_ignores_the_header(self, settings: Settings) -> None:
        assert self._ip(settings, 0, "1.1.1.1") == "10.9.9.9"

    def test_no_header_falls_back_to_the_socket(self, settings: Settings) -> None:
        assert self._ip(settings, 1) == "10.9.9.9"

    def test_fewer_entries_than_hops_take_the_outermost(self, settings: Settings) -> None:
        assert self._ip(settings, 3, "1.1.1.1, 2.2.2.2") == "1.1.1.1"

    def test_several_header_lines_are_read_as_one_list(self, settings: Settings) -> None:
        assert self._ip(settings, 1, "1.1.1.1", "4.4.4.4") == "4.4.4.4"

    def test_something_that_is_not_an_address_is_ignored(self, settings: Settings) -> None:
        """그대로 두면 IP 칼럼(45자)에 넣다가 500 이 난다."""
        assert self._ip(settings, 1, "1.1.1.1, " + "x" * 80) == "10.9.9.9"

    def test_ipv6_is_kept(self, settings: Settings) -> None:
        assert self._ip(settings, 1, "2001:db8::1") == "2001:db8::1"


class TestSessionRevocation:
    """기기 하나만 끊는 길. 전부 끊으면 지금 쓰는 자리에서도 튕겨 나간다."""

    async def test_one_device_goes_and_the_rest_stay(self, app_client: httpx.AsyncClient) -> None:
        first = _auth(await _login(app_client))
        second = _auth(await _login(app_client))

        rows = (await app_client.get(f"{BASE}/auth/sessions", headers=second)).json()
        other = next(r for r in rows if not r["is_current"])

        killed = await app_client.delete(f"{BASE}/auth/sessions/{other['id']}", headers=second)
        assert killed.status_code == 204

        # 끊은 쪽은 즉시 죽고, 끊은 사람 자신은 그대로 붙어 있다.
        assert (await app_client.get(f"{BASE}/auth/me", headers=first)).status_code == 401
        assert (await app_client.get(f"{BASE}/auth/me", headers=second)).status_code == 200

    async def test_someone_elses_session_is_not_revealed(
        self, app_client: httpx.AsyncClient, settings: Settings
    ) -> None:
        """404 를 주면 세션 id 를 넣어 보며 남의 세션 존재를 확인할 수 있다.
        조용히 204 를 주되 **끊지는 않는다**."""
        victim = _auth(await _login(app_client))
        victim_sessions = (await app_client.get(f"{BASE}/auth/sessions", headers=victim)).json()
        target = victim_sessions[0]["id"]

        invited = await _invited_user(app_client, settings)
        r = await app_client.delete(f"{BASE}/auth/sessions/{target}", headers=invited)
        assert r.status_code == 204
        assert (await app_client.get(f"{BASE}/auth/me", headers=victim)).status_code == 200

    async def test_admin_revokes_another_users_sessions(
        self, app_client: httpx.AsyncClient
    ) -> None:
        """퇴사·기기 분실 때 관리자가 하는 일. 원격 폐기가 없으면 비밀번호를
        강제로 바꾸는 수밖에 없다."""
        victim_tokens = await _login(app_client)
        victim = _auth(victim_tokens)
        me = (await app_client.get(f"{BASE}/auth/me", headers=victim)).json()

        admin = _auth(await _login(app_client))
        # 남의 자리에서 사람을 쫓아내는 일이다. 이제 실제 2FA 통과를 요구한다.
        await _enroll_totp(app_client, admin)
        r = await app_client.delete(f"{BASE}/users/{me['id']}/sessions", headers=admin)
        assert r.status_code == 204
        assert (await app_client.get(f"{BASE}/auth/me", headers=victim)).status_code == 401


class TestAuditLog:
    """감사 로그 조회. 쓰기만 되고 읽을 길이 없으면 감사에 대응할 수 없다."""

    async def test_login_shows_up(self, app_client: httpx.AsyncClient) -> None:
        headers = _auth(await _login(app_client))
        r = await app_client.get(f"{BASE}/audit", headers=headers)
        assert r.status_code == 200, r.text
        rows = r.json()["items"]
        assert rows, "로그인은 반드시 남는다"
        # 최신순이다. 감사 로그는 늘 "방금 무슨 일이 있었나" 부터 본다.
        assert rows[0]["action"] == "auth.login.succeeded"
        # id 만 주면 화면에서 사람을 못 알아본다.
        assert rows[0]["actor_email"] == ADMIN_EMAIL

    async def test_filters_by_action_and_prefix(self, app_client: httpx.AsyncClient) -> None:
        headers = _auth(await _login(app_client))
        await app_client.post(
            f"{BASE}/auth/login", json={"email": ADMIN_EMAIL, "password": "wrong-password-here"}
        )

        exact = await app_client.get(f"{BASE}/audit?action=auth.login.failed", headers=headers)
        assert [r["action"] for r in exact.json()["items"]] == ["auth.login.failed"]

        # 점으로 끝나면 그 영역 전체다.
        area = await app_client.get(f"{BASE}/audit?action=auth.", headers=headers)
        actions = {r["action"] for r in area.json()["items"]}
        assert {"auth.login.failed", "auth.login.succeeded"} <= actions

    async def test_pages_backwards_without_repeating(self, app_client: httpx.AsyncClient) -> None:
        """같은 밀리초에 여러 행이 쌓여도 커서가 흔들리면 안 된다 — 로그인
        폭주 때 실제로 그렇게 들어온다."""
        headers = _auth(await _login(app_client))
        for _ in range(6):
            await app_client.post(
                f"{BASE}/auth/login", json={"email": ADMIN_EMAIL, "password": "nope-nope-nope"}
            )

        first = (await app_client.get(f"{BASE}/audit?limit=3", headers=headers)).json()
        assert first["next_cursor"]
        second = (
            await app_client.get(
                f"{BASE}/audit?limit=3&cursor={first['next_cursor']}", headers=headers
            )
        ).json()

        ids = [r["id"] for r in first["items"]] + [r["id"] for r in second["items"]]
        assert len(ids) == len(set(ids))

    async def test_actions_come_from_constants(self, app_client: httpx.AsyncClient) -> None:
        """아직 한 번도 안 일어난 행동도 목록에 있어야 한다. 없으면 화면에서
        "그런 건 기록 안 하나" 로 읽힌다."""
        headers = _auth(await _login(app_client))
        r = await app_client.get(f"{BASE}/audit/actions", headers=headers)
        assert r.status_code == 200
        assert "auth.refresh.reuse_detected" in r.json()

    async def test_export_is_csv_with_a_bom(self, app_client: httpx.AsyncClient) -> None:
        """BOM 이 없으면 엑셀이 UTF-8 을 로컬 인코딩으로 읽어 한국어가 깨진다."""
        headers = _auth(await _login(app_client))
        r = await app_client.get(f"{BASE}/audit/export", headers=headers)
        assert r.status_code == 200, r.text
        assert r.headers["content-type"].startswith("text/csv")
        # 감사 로그는 사용자별 ACL 을 탄다. 중간 캐시에 남으면 안 된다.
        assert r.headers["cache-control"] == "no-store"
        assert r.content.startswith(b"\xef\xbb\xbf")

        text = r.content.decode("utf-8-sig")
        assert text.splitlines()[0].startswith("created_at,action,actor_email")
        assert ADMIN_EMAIL in text

    async def test_without_the_permission_it_is_refused(
        self, app_client: httpx.AsyncClient, settings: Settings
    ) -> None:
        """목록 하나가 조직의 활동 전부를 드러낸다."""
        invited = await _invited_user(app_client, settings)
        assert (await app_client.get(f"{BASE}/audit", headers=invited)).status_code == 403
        assert (await app_client.get(f"{BASE}/audit/actions", headers=invited)).status_code == 403
        # 거절이 빈 파일로 보이면 안 된다 — 헤더가 나간 뒤에 막으면 그렇게 된다.
        assert (await app_client.get(f"{BASE}/audit/export", headers=invited)).status_code == 403


class TestCursorOverHttp:
    async def test_a_broken_cursor_is_refused_not_a_crash(
        self, app_client: httpx.AsyncClient
    ) -> None:
        """커서는 클라이언트가 들고 다니다 돌려주는 값이다. 디코딩은 되는데 안이
        틀린 커서가 500 이면 안 된다."""
        from ieum.core.pagination import encode_cursor

        headers = _auth(await _login(app_client))
        broken = encode_cursor({"id": "not-a-uuid"})
        for path in ("/users", "/audit"):
            r = await app_client.get(f"{BASE}{path}?cursor={broken}", headers=headers)
            assert r.status_code == 422, (path, r.text)
            assert r.json()["error"]["code"] == "common.invalid_cursor"

    async def test_every_cursor_list_refuses_a_broken_cursor(
        self, app_client: httpx.AsyncClient
    ) -> None:
        """사용자·감사 목록만이 아니다. 커서를 읽는 목록마다 같은 길을 지나야
        한다 — 한 곳이라도 `payload["id"]` 를 그대로 읽으면 그 목록이 500 이다."""
        from ieum.core.pagination import encode_cursor

        headers = _auth(await _login(app_client))
        cases = {
            "/projects": encode_cursor({"key": 7}),
            "/spaces": encode_cursor({"key": ["x"]}),
            "/notifications": encode_cursor({"id": "not-a-uuid"}),
        }
        for path, broken in cases.items():
            r = await app_client.get(f"{BASE}{path}?cursor={broken}", headers=headers)
            assert r.status_code == 422, (path, r.text)
            assert r.json()["error"]["code"] == "common.invalid_cursor"


class TestReinviteOverHttp:
    async def test_the_invite_mailed_before_the_reinvite_is_dead(
        self, app_client: httpx.AsyncClient, settings: Settings
    ) -> None:
        """다시 초대하면 계정이 `invited` 로 돌아간다. 상태만 보면 그 전에 나간
        초대 메일이 다시 통한다 — 라우터가 토큰의 세대를 서비스에 넘겨야 막힌다."""
        from ieum.modules.identity.invites import encode_invite_token

        admin = _auth(await _login(app_client))
        await _enroll_totp(app_client, admin)  # 다시 초대는 step-up 이다.
        invited = await app_client.post(
            f"{BASE}/users/invite",
            json={"email": f"again-{uuid4().hex[:10]}@example.com", "display_name": "Again"},
            headers=admin,
        )
        user_id = UUID(invited.json()["id"])
        old = encode_invite_token(user_id, settings)
        first = await app_client.post(
            f"{BASE}/users/accept-invite", json={"token": old, "password": INVITED_PASSWORD}
        )
        assert first.status_code == 200, first.text

        r = await app_client.post(f"{BASE}/users/{user_id}/reinvite", headers=admin)
        assert r.status_code == 200, r.text

        stale = await app_client.post(
            f"{BASE}/users/accept-invite", json={"token": old, "password": "attacker-pass-1234"}
        )
        assert stale.status_code == 422, stale.text
        assert stale.json()["error"]["code"] == "identity.invite_expired"

        fresh = encode_invite_token(user_id, settings, generation=1)
        ok = await app_client.post(
            f"{BASE}/users/accept-invite", json={"token": fresh, "password": INVITED_PASSWORD}
        )
        assert ok.status_code == 200, ok.text


async def _invited_user(client: httpx.AsyncClient, settings: Settings) -> dict[str, str]:
    """아무 권한도 없는 계정. 초대받은 사람에게는 아무 권한도 없다."""
    from ieum.modules.identity.invites import encode_invite_token

    admin = _auth(await _login(client))
    email = f"nobody-{uuid4().hex[:10]}@example.com"
    invited = await client.post(
        f"{BASE}/users/invite",
        json={"email": email, "display_name": "Nobody"},
        headers=admin,
    )
    assert invited.status_code == 201, invited.text

    password = "nobody-password-1234"
    token = encode_invite_token(UUID(invited.json()["id"]), settings)
    accepted = await client.post(
        f"{BASE}/users/accept-invite", json={"token": token, "password": password}
    )
    assert accepted.status_code == 200, accepted.text

    signed_in = await client.post(f"{BASE}/auth/login", json={"email": email, "password": password})
    assert signed_in.status_code == 200, signed_in.text
    return _auth(dict(signed_in.json()))


class TestMFAPolicy:
    """조직·역할 정책으로 2FA 를 강제한다 (auth.md 3절).

    켜 놓고 등록할 길을 안 열어 주면 계정이 잠긴다. 그 회귀를 여기서 막는다.

    정책을 켠 **뒤에** 로그인하면 그 세션은 미완료 상태라 정책 API 까지
    막힌다. 그래서 스위치는 켜기 **전에** 잡아 둔 세션으로 다룬다 — 실제
    관리자도 화면을 열어 둔 채 켠다.
    """

    @staticmethod
    async def _turn_on(client: httpx.AsyncClient, headers: dict[str, str]) -> httpx.Response:
        return await client.put(
            f"{BASE}/admin/security", json={"require_mfa": True}, headers=headers
        )

    async def test_policy_forces_enrollment_not_a_dead_end(
        self, app_client: httpx.AsyncClient
    ) -> None:
        """켜라고는 하는데 켤 것이 없으면, 확인 화면은 만들 수 없는 코드를
        요구한다. 등록으로 보내야 한다."""
        admin = _auth(await _login(app_client))
        assert (await self._turn_on(app_client, admin)).status_code == 200

        body = await self._relogin(app_client, ADMIN_EMAIL, ADMIN_PASSWORD)
        assert body["mfa_required"] is True
        assert body["mfa_enrollment_required"] is True

        # 보호된 API 도 "등록하라" 고 말한다. "코드를 넣으라" 가 아니다.
        me = await app_client.get(f"{BASE}/auth/me", headers=_auth(body))
        assert me.status_code == 403
        assert me.json()["error"]["code"] == "auth.mfa_enrollment_required"

    async def test_already_open_sessions_keep_working(self, app_client: httpx.AsyncClient) -> None:
        """정책은 **다음 로그인부터** 문다. 켜는 순간 모두가 튕겨 나가면
        관리자 자신도 스위치를 되돌릴 수 없다."""
        admin = _auth(await _login(app_client))
        assert (await self._turn_on(app_client, admin)).status_code == 200
        assert (await app_client.get(f"{BASE}/auth/me", headers=admin)).status_code == 200

    async def test_a_role_can_require_it(
        self, app_client: httpx.AsyncClient, settings: Settings
    ) -> None:
        """관리자·상담원처럼 남의 데이터를 보는 자리에 붙인다. 조직 전체를
        켜지 않고도 강제할 수 있어야 한다."""
        # 초대를 **먼저** 만든다. 관리자가 2FA 를 등록하고 나면 그 뒤의 로그인은
        # 미완료 세션이라, 그 세션으로는 초대조차 못 보낸다.
        invited = await _invited_user(app_client, settings)
        me = (await app_client.get(f"{BASE}/auth/me", headers=invited)).json()

        admin = _auth(await _login(app_client))
        # 역할 정의·할당은 step-up 대상이다. 실제 2FA 통과가 필요하다.
        await _enroll_totp(app_client, admin)

        role = await app_client.post(
            f"{BASE}/roles",
            json={
                "name": f"Auditor {uuid4().hex[:6]}",
                "scope_kind": "global",
                "grants": ["identity.audit.view"],
                "require_mfa": True,
            },
            headers=admin,
        )
        assert role.status_code == 201, role.text
        assert role.json()["require_mfa"] is True

        assigned = await app_client.post(
            f"{BASE}/roles/assignments",
            json={
                "role_id": role.json()["id"],
                "scope_kind": "global",
                "principal_kind": "user",
                "principal_id": me["id"],
            },
            headers=admin,
        )
        assert assigned.status_code == 204, assigned.text

        again = await self._relogin(app_client, me["email"])
        assert again["mfa_enrollment_required"] is True
        # 역할을 안 받은 사람은 그대로다. 정책이 조직 전체로 새면 안 된다.
        untouched = await self._relogin(app_client, ADMIN_EMAIL, ADMIN_PASSWORD)
        assert untouched["mfa_enrollment_required"] is False

    async def test_enrolling_opens_the_session_right_away(
        self, app_client: httpx.AsyncClient
    ) -> None:
        """방금 맞힌 코드가 소지 증명이다. 또 물으면 사람은 "안 되는구나" 로
        읽는다."""
        admin = _auth(await _login(app_client))
        assert (await self._turn_on(app_client, admin)).status_code == 200

        tokens = await self._relogin(app_client, ADMIN_EMAIL, ADMIN_PASSWORD)
        pending = _auth(tokens)
        assert tokens["mfa_enrollment_required"] is True

        enrollment = await app_client.post(f"{BASE}/auth/mfa/totp/enroll", headers=pending)
        assert enrollment.status_code == 200, enrollment.text
        confirmed = await app_client.post(
            f"{BASE}/auth/mfa/totp/{enrollment.json()['credential_id']}/confirm",
            json={"code": pyotp.TOTP(enrollment.json()["secret"]).now()},
            headers=pending,
        )
        assert confirmed.status_code == 204, confirmed.text

        # 등록을 마친 그 세션이 바로 열려야 한다.
        me = await app_client.get(f"{BASE}/auth/me", headers=pending)
        assert me.status_code == 200, me.text

    async def test_the_policy_is_audited(self, app_client: httpx.AsyncClient) -> None:
        admin = _auth(await _login(app_client))
        await self._turn_on(app_client, admin)

        rows = (
            await app_client.get(
                f"{BASE}/audit?action=org.security.mfa_policy_changed", headers=admin
            )
        ).json()["items"]
        assert rows, "보안 정책 변경은 반드시 남는다"
        assert rows[0]["metadata"]["require_mfa"] is True

    async def test_without_the_permission_it_is_refused(
        self, app_client: httpx.AsyncClient, settings: Settings
    ) -> None:
        invited = await _invited_user(app_client, settings)
        read = await app_client.get(f"{BASE}/admin/security", headers=invited)
        assert read.status_code == 403
        write = await app_client.put(
            f"{BASE}/admin/security", json={"require_mfa": True}, headers=invited
        )
        assert write.status_code == 403

    @staticmethod
    async def _relogin(
        client: httpx.AsyncClient, email: str, password: str = INVITED_PASSWORD
    ) -> dict[str, Any]:
        signed_in = await client.post(
            f"{BASE}/auth/login", json={"email": email, "password": password}
        )
        assert signed_in.status_code == 200, signed_in.text
        return dict(signed_in.json())


class TestMFACannotBeRefreshedAway:
    """비밀번호만 통과한 세션은 리프레시해도 미완료여야 한다.

    로테이션이 완료 상태를 새로 만들어 주면, 2FA 를 켜 둔 계정도 비밀번호
    하나로 열린다 — 로그인 직후 `/auth/refresh` 한 번이면 끝이다.
    """

    async def test_rotating_a_pending_session_does_not_satisfy_mfa(
        self, app_client: httpx.AsyncClient
    ) -> None:
        admin = _auth(await _login(app_client))
        assert (
            await app_client.put(
                f"{BASE}/admin/security", json={"require_mfa": True}, headers=admin
            )
        ).status_code == 200

        pending = await app_client.post(
            f"{BASE}/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}
        )
        assert pending.json()["mfa_required"] is True

        rotated = await app_client.post(
            f"{BASE}/auth/refresh", json={"refresh_token": pending.json()["refresh_token"]}
        )
        assert rotated.status_code == 200, rotated.text
        # 여기가 무너지면 2FA 는 장식이다.
        assert rotated.json()["mfa_required"] is True

        blocked = await app_client.get(f"{BASE}/auth/me", headers=_auth(rotated.json()))
        assert blocked.status_code == 403, blocked.text


class TestStepUpNeedsRealMFA:
    """step-up 은 "사람이 방금 MFA 를 다시 통과했다" 는 뜻이어야 한다.

    MFA 를 등록하지 않은 계정은 로그인 자체가 `mfa_satisfied_at` 을 채운다.
    그 값만 보면 2FA 가 없는 관리자가 민감 작업을 전부 통과한다 — 보호가
    사실상 없다. PAT 발급만 확인된 TOTP 를 따로 요구해 이 구멍을 피해 갔다.
    """

    async def test_without_mfa_sensitive_work_is_refused(
        self, app_client: httpx.AsyncClient
    ) -> None:
        headers = _auth(await _login(app_client))
        # 시드 관리자는 2FA 를 등록하지 않았다. 역할 정의 변경은 되돌리기
        # 어려운 작업이라 step-up 대상이다(auth.md 3절).
        r = await app_client.post(
            f"{BASE}/roles",
            json={"name": f"Nope {uuid4().hex[:6]}", "scope_kind": "global", "grants": []},
            headers=headers,
        )
        assert r.status_code == 403, r.text
        assert r.json()["error"]["code"] == "auth.step_up_requires_mfa"

    async def test_after_enrolling_it_goes_through(self, app_client: httpx.AsyncClient) -> None:
        headers = _auth(await _login(app_client))
        await _enroll_totp(app_client, headers)

        r = await app_client.post(
            f"{BASE}/roles",
            json={"name": f"Yes {uuid4().hex[:6]}", "scope_kind": "global", "grants": []},
            headers=headers,
        )
        assert r.status_code == 201, r.text

    async def test_rotation_keeps_the_proof(self, app_client: httpx.AsyncClient) -> None:
        """토큰이 회전해도 "통과했다" 는 사실은 남아야 한다. 안 그러면 15분마다
        인증기를 다시 꺼내야 한다."""
        tokens = await _login(app_client)
        await _enroll_totp(app_client, _auth(tokens))

        rotated = await app_client.post(
            f"{BASE}/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
        )
        assert rotated.status_code == 200, rotated.text

        r = await app_client.post(
            f"{BASE}/roles",
            json={"name": f"Kept {uuid4().hex[:6]}", "scope_kind": "global", "grants": []},
            headers=_auth(rotated.json()),
        )
        assert r.status_code == 201, r.text


class TestIdpAdmin:
    """IdP 설정을 쥐면 **누구로든 로그인할 수 있다.**

    발급자와 JWKS 를 바꾸면 자기 키로 서명한 토큰이 통과한다. 그래서 step-up
    대상이고, 시크릿은 어떤 응답에도 나오지 않아야 한다.
    """

    BODY: ClassVar[dict[str, Any]] = {
        "name": "Corp",
        "issuer": "https://idp.corp.example.com",
        "client_id": "ieum",
        "client_secret": "super-secret-value",
        "authorization_endpoint": "https://idp.corp.example.com/authorize",
        "token_endpoint": "https://idp.corp.example.com/token",
        "jwks_uri": "https://idp.corp.example.com/jwks",
        "email_domains": ["corp.example.com"],
    }

    async def test_registering_needs_step_up(self, app_client: httpx.AsyncClient) -> None:
        headers = _auth(await _login(app_client))
        r = await app_client.post(f"{BASE}/admin/sso/providers", json=self.BODY, headers=headers)
        assert r.status_code == 403, r.text
        assert r.json()["error"]["code"] == "auth.step_up_requires_mfa"

    async def test_the_secret_never_comes_back(self, app_client: httpx.AsyncClient) -> None:
        headers = _auth(await _login(app_client))
        await _enroll_totp(app_client, headers)

        created = await app_client.post(
            f"{BASE}/admin/sso/providers", json=self.BODY, headers=headers
        )
        assert created.status_code == 201, created.text
        assert "super-secret-value" not in created.text
        assert "client_secret" not in created.json()

        listed = await app_client.get(f"{BASE}/admin/sso/providers", headers=headers)
        assert listed.status_code == 200
        assert "super-secret-value" not in listed.text

    async def test_the_public_list_shows_only_names(self, app_client: httpx.AsyncClient) -> None:
        """로그인 **전에** 부르는 목록이다. 엔드포인트·클레임 설정까지 흘리면
        조직의 IdP 구성이 통째로 드러난다."""
        headers = _auth(await _login(app_client))
        await _enroll_totp(app_client, headers)
        await app_client.post(f"{BASE}/admin/sso/providers", json=self.BODY, headers=headers)

        # 익명으로 부른다.
        public = await app_client.get(f"{BASE}/auth/sso/providers")
        assert public.status_code == 200, public.text
        rows = public.json()
        assert rows and rows[0]["name"] == "Corp"
        # 종류는 준다 — 시작하는 경로가 갈려서(OIDC/SAML) 화면이 알아야 한다.
        # 그 밖에는 아무것도 나가지 않는다.
        assert set(rows[0]) == {"id", "name", "kind"}, rows[0]
        assert rows[0]["kind"] == "oidc"

    async def test_disabling_hides_it_from_the_login_screen(
        self, app_client: httpx.AsyncClient
    ) -> None:
        headers = _auth(await _login(app_client))
        await _enroll_totp(app_client, headers)
        created = await app_client.post(
            f"{BASE}/admin/sso/providers", json=self.BODY, headers=headers
        )
        provider_id = created.json()["id"]

        off = await app_client.post(
            f"{BASE}/admin/sso/providers/{provider_id}/disable", headers=headers
        )
        assert off.status_code == 204, off.text
        assert (await app_client.get(f"{BASE}/auth/sso/providers")).json() == []

    async def test_disabling_is_not_a_one_way_door(self, app_client: httpx.AsyncClient) -> None:
        """끈 IdP 는 관리 목록에 **남아 있어야** 하고 다시 켜져야 한다.

        목록에서 사라지면 관리자는 다시 켤 대상을 못 고른다. 같은 발급자로
        새로 등록하는 길도 유일 제약이 막으므로, 끄는 순간 그 IdP 가 영구히
        손에서 벗어난다.
        """
        headers = _auth(await _login(app_client))
        await _enroll_totp(app_client, headers)
        created = await app_client.post(
            f"{BASE}/admin/sso/providers", json=self.BODY, headers=headers
        )
        provider_id = created.json()["id"]
        await app_client.post(f"{BASE}/admin/sso/providers/{provider_id}/disable", headers=headers)

        listed = await app_client.get(f"{BASE}/admin/sso/providers", headers=headers)
        assert listed.status_code == 200, listed.text
        rows = {row["id"]: row for row in listed.json()}
        assert provider_id in rows, "꺼진 IdP 가 관리 목록에서 사라졌다"
        assert rows[provider_id]["is_enabled"] is False

        on = await app_client.post(
            f"{BASE}/admin/sso/providers/{provider_id}/enable", headers=headers
        )
        assert on.status_code == 204, on.text
        public = await app_client.get(f"{BASE}/auth/sso/providers")
        assert [row["id"] for row in public.json()] == [provider_id]

    async def test_registering_the_same_issuer_twice_is_a_conflict(
        self, app_client: httpx.AsyncClient
    ) -> None:
        """같은 (발급자, 클라이언트) 는 하나뿐이다. 두 번째 등록이 유일 제약에
        그대로 부딪히면 500 이 나가고, 화면에는 "내부 오류" 만 뜬다 — 관리자는
        무엇이 겹쳤는지 알 수 없다."""
        headers = _auth(await _login(app_client))
        await _enroll_totp(app_client, headers)
        first = await app_client.post(
            f"{BASE}/admin/sso/providers", json=self.BODY, headers=headers
        )
        assert first.status_code == 201, first.text

        again = await app_client.post(
            f"{BASE}/admin/sso/providers",
            json={**self.BODY, "name": "Corp (again)"},
            headers=headers,
        )
        assert again.status_code == 409, again.text
        assert again.json()["error"]["code"] == "identity.idp_already_registered"


class TestSuspendAndReactivate:
    """계정 정지.

    정지는 **즉시** 물어야 한다. 인증 경로가 매 요청 DB 를 치므로 정지한
    순간부터 그 사람의 토큰은 거절된다 — JWT 를 세션으로 쓰지 않는 이유가
    이것이다.
    """

    async def _admin(self, client: httpx.AsyncClient) -> dict[str, str]:
        headers = _auth(await _login(client))
        # `USER_MANAGE` 는 step-up 대상이다. 실제 2FA 통과가 필요하다.
        await _enroll_totp(client, headers)
        return headers

    async def test_needs_step_up(self, app_client: httpx.AsyncClient, settings: Settings) -> None:
        """2FA 를 통과하지 않은 관리자 세션으로는 못 잠근다. 자리를 비운
        화면으로 남의 계정을 잠글 수 있으면 그건 보호가 아니다."""
        victim = (
            await app_client.get(
                f"{BASE}/auth/me", headers=await _invited_user(app_client, settings)
            )
        ).json()
        plain = _auth(await _login(app_client))

        r = await app_client.post(f"{BASE}/users/{victim['id']}/suspend", headers=plain)
        assert r.status_code == 403, r.text
        assert r.json()["error"]["code"] == "auth.step_up_requires_mfa"

    async def test_suspending_cuts_the_session_immediately(
        self, app_client: httpx.AsyncClient, settings: Settings
    ) -> None:
        person = await _invited_user(app_client, settings)
        me = (await app_client.get(f"{BASE}/auth/me", headers=person)).json()

        admin = await self._admin(app_client)
        r = await app_client.post(f"{BASE}/users/{me['id']}/suspend", headers=admin)
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "suspended"

        # 이미 열려 있던 세션이 그 자리에서 끊긴다.
        blocked = await app_client.get(f"{BASE}/auth/me", headers=person)
        assert blocked.status_code == 401, blocked.text

        # 다시 로그인해도 안 된다.
        again = await app_client.post(
            f"{BASE}/auth/login", json={"email": me["email"], "password": INVITED_PASSWORD}
        )
        assert again.status_code == 401, again.text

    async def test_reactivating_brings_them_back(
        self, app_client: httpx.AsyncClient, settings: Settings
    ) -> None:
        person = await _invited_user(app_client, settings)
        me = (await app_client.get(f"{BASE}/auth/me", headers=person)).json()
        admin = await self._admin(app_client)

        await app_client.post(f"{BASE}/users/{me['id']}/suspend", headers=admin)
        back = await app_client.post(f"{BASE}/users/{me['id']}/reactivate", headers=admin)
        assert back.status_code == 200, back.text
        assert back.json()["status"] == "active"

        # **옛 토큰은 되살아나지 않는다.** 정지가 세션을 끊었으므로 되살려도
        # 그 브라우저는 다시 로그인해야 한다. 안 끊으면 "정지했다" 가
        # "잠깐 쉬게 했다" 가 된다.
        old_token = await app_client.get(f"{BASE}/auth/me", headers=person)
        assert old_token.status_code == 401, old_token.text

        signed_in = await app_client.post(
            f"{BASE}/auth/login", json={"email": me["email"], "password": INVITED_PASSWORD}
        )
        assert signed_in.status_code == 200, signed_in.text

    async def test_reactivating_an_unaccepted_invite_goes_back_to_invited(
        self, app_client: httpx.AsyncClient
    ) -> None:
        """초대만 받고 수락하지 않은 사람을 `active` 로 두면 로그인할 수단이
        없는 활성 계정이 된다 — 초대 링크는 `invited` 를 기대한다."""
        admin = await self._admin(app_client)
        invited = await app_client.post(
            f"{BASE}/users/invite",
            json={"email": f"pending-{uuid4().hex[:8]}@example.com", "display_name": "Pending"},
            headers=admin,
        )
        assert invited.status_code == 201, invited.text
        user_id = invited.json()["id"]
        assert invited.json()["status"] == "invited"

        await app_client.post(f"{BASE}/users/{user_id}/suspend", headers=admin)
        back = await app_client.post(f"{BASE}/users/{user_id}/reactivate", headers=admin)
        assert back.status_code == 200, back.text
        assert back.json()["status"] == "invited"

    async def test_you_cannot_suspend_yourself(self, app_client: httpx.AsyncClient) -> None:
        """마지막 관리자였다면 그 조직은 관리 화면을 영구히 잃는다 —
        되돌릴 사람이 없다."""
        admin = await self._admin(app_client)
        me = (await app_client.get(f"{BASE}/auth/me", headers=admin)).json()

        r = await app_client.post(f"{BASE}/users/{me['id']}/suspend", headers=admin)
        assert r.status_code == 409, r.text
        assert r.json()["error"]["code"] == "identity.cannot_suspend_self"

    async def test_requiring_mfa_for_one_person(
        self, app_client: httpx.AsyncClient, settings: Settings
    ) -> None:
        """조직 전체를 켜지 않고 한 사람에게만 강제한다 (auth.md 3절)."""
        person = await _invited_user(app_client, settings)
        me = (await app_client.get(f"{BASE}/auth/me", headers=person)).json()
        assert me["require_mfa"] is False

        admin = await self._admin(app_client)
        r = await app_client.patch(
            f"{BASE}/users/{me['id']}", json={"require_mfa": True}, headers=admin
        )
        assert r.status_code == 200, r.text
        assert r.json()["require_mfa"] is True

        again = await app_client.post(
            f"{BASE}/auth/login", json={"email": me["email"], "password": INVITED_PASSWORD}
        )
        assert again.json()["mfa_enrollment_required"] is True

    async def test_patching_me_still_reaches_the_profile_route(
        self, app_client: httpx.AsyncClient
    ) -> None:
        """`/users/{user_id}` 가 `/users/me` 를 가리면 본인 설정이 422 가 된다.
        선언 순서 하나에 달려 있어 회귀로 고정한다."""
        headers = _auth(await _login(app_client))
        r = await app_client.patch(f"{BASE}/users/me", json={"locale": "ko"}, headers=headers)
        assert r.status_code == 200, r.text
        assert r.json()["locale"] == "ko"


class TestGroupsApi:
    """그룹 관리 라우트. 배선(권한·커밋·응답 모양)만 본다 — 규칙 자체는
    `test_admin_groups.py` 가 서비스 층에서 고정한다."""

    async def test_a_group_round_trips_through_the_api(
        self, app_client: httpx.AsyncClient, settings: Settings
    ) -> None:
        admin = _auth(await _login(app_client))
        person = await _invited_user(app_client, settings)
        me = (await app_client.get(f"{BASE}/auth/me", headers=person)).json()

        created = await app_client.post(
            f"{BASE}/groups",
            json={"name": "Platform", "description": "물건 굴리는 사람들"},
            headers=admin,
        )
        assert created.status_code == 201, created.text
        group = created.json()
        assert group["source"] == "local"
        assert group["member_count"] == 0

        added = await app_client.post(
            f"{BASE}/groups/{group['id']}/members", json={"user_id": me["id"]}, headers=admin
        )
        assert added.status_code == 204, added.text

        listed = await app_client.get(f"{BASE}/groups", headers=admin)
        assert listed.status_code == 200, listed.text
        assert [(g["name"], g["member_count"]) for g in listed.json()] == [("Platform", 1)]

        members = await app_client.get(f"{BASE}/groups/{group['id']}/members", headers=admin)
        assert [u["email"] for u in members.json()] == [me["email"]]

        removed = await app_client.delete(
            f"{BASE}/groups/{group['id']}/members/{me['id']}", headers=admin
        )
        assert removed.status_code == 204, removed.text

        gone = await app_client.delete(f"{BASE}/groups/{group['id']}", headers=admin)
        assert gone.status_code == 204, gone.text
        assert (await app_client.get(f"{BASE}/groups", headers=admin)).json() == []

    async def test_group_management_does_not_need_step_up(
        self, app_client: httpx.AsyncClient
    ) -> None:
        """`GROUP_MANAGE` 에는 step-up 을 붙이지 않았다 — 사람을 팀에 넣는
        일은 매일 하는 일이고, 매번 2FA 를 요구하면 아무도 쓰지 않는다.
        여기서 못 박는다: 정책을 나중에 바꾸려면 이 단언을 먼저 봐야 한다."""
        admin = _auth(await _login(app_client))
        r = await app_client.post(f"{BASE}/groups", json={"name": "Ops"}, headers=admin)
        assert r.status_code == 201, r.text
