"""첫 관리자는 **한 번만** 만들고, 권한도 그때만 준다.

시드는 판을 올리거나 컨테이너를 다시 만들 때마다 돈다. 예전에는 기본 관리자의
역할이 없으면 그때마다 다시 줘서, 사람이 거둔 권한이 재시작 한 번에 돌아왔다.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ieum.config import Settings
from ieum.core.permissions import Scope
from ieum.modules.identity.models import User, UserGroup
from ieum.modules.identity.repository import UserRepository
from ieum.modules.org.models import Role, RoleAssignment
from ieum.modules.org.repository import RoleRepository
from ieum.seed import KNOWN_ADMIN_PASSWORDS, seed

EMAIL = "seed-admin-guard@example.com"
ENV_EXAMPLE = Path(__file__).resolve().parents[3] / ".env.example"


@pytest.fixture(autouse=True)
def _seed_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEED_ADMIN_EMAIL", EMAIL)
    monkeypatch.setenv("SEED_ADMIN_PASSWORD", "a-long-seed-password-1")
    for name in ("EMAIL", "PASSWORD", "TOTP_SECRET"):
        monkeypatch.delenv(f"SEED_MFA_ADMIN_{name}", raising=False)


async def _seed(session: AsyncSession, settings: Settings) -> None:
    await seed(session, settings)
    await session.flush()  # 세션이 autoflush 를 안 한다


@pytest.fixture
async def admin_role(session: AsyncSession, settings: Settings) -> Role:
    """시드를 한 번 돌리고, 관리자가 `EMAIL` 하나뿐인 상태로 만든다."""
    await _seed(session, settings)
    role = await RoleRepository(session).get_by_name("Administrator", "global")
    assert role is not None
    admin = await UserRepository(session).get_by_email(EMAIL)
    assert admin is not None
    await session.execute(
        delete(RoleAssignment).where(
            RoleAssignment.role_id == role.id, RoleAssignment.principal_id != admin.id
        )
    )
    return role


async def _is_admin(session: AsyncSession, role: Role) -> bool:
    stmt = (
        select(RoleAssignment.id)
        .join(User, User.id == RoleAssignment.principal_id)
        .where(RoleAssignment.role_id == role.id, User.email == EMAIL)
    )
    return (await session.execute(stmt)).scalar_one_or_none() is not None


async def _revoke_and_assign_to(
    session: AsyncSession, role: Role, kind: str, principal: User | UserGroup
) -> None:
    await session.execute(delete(RoleAssignment).where(RoleAssignment.role_id == role.id))
    session.add(principal)
    await session.flush()
    RoleRepository(session).assign(
        role_id=role.id, scope=Scope.global_(), principal_kind=kind, principal_id=principal.id
    )
    await session.flush()


async def test_a_new_admin_gets_the_role(session: AsyncSession, admin_role: Role) -> None:
    assert await _is_admin(session, admin_role)


async def test_a_revoked_role_does_not_come_back(
    session: AsyncSession, settings: Settings, admin_role: Role
) -> None:
    other = User(email="other-admin@example.com", display_name="다른 관리자", status="active")
    await _revoke_and_assign_to(session, admin_role, "user", other)
    await _seed(session, settings)
    assert not await _is_admin(session, admin_role)


async def test_an_admin_group_counts_even_before_it_has_members(
    session: AsyncSession, settings: Settings, admin_role: Role
) -> None:
    await _revoke_and_assign_to(session, admin_role, "group", UserGroup(name="seed-admins"))
    await _seed(session, settings)
    assert not await _is_admin(session, admin_role)


async def test_it_comes_back_when_nobody_else_can_get_in(
    session: AsyncSession, settings: Settings, admin_role: Role
) -> None:
    """남은 관리자가 정지된 사람뿐이면 아무도 못 들어온다."""
    gone = User(email="gone-admin@example.com", display_name="떠난 관리자", status="suspended")
    await _revoke_and_assign_to(session, admin_role, "user", gone)
    await _seed(session, settings)
    assert await _is_admin(session, admin_role)


async def test_an_empty_email_means_the_default(
    session: AsyncSession, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """compose 는 안 적은 변수를 빈 문자열로 넘긴다."""
    monkeypatch.setenv("SEED_ADMIN_EMAIL", "")
    await _seed(session, settings)
    users = UserRepository(session)
    assert await users.get_by_email("") is None
    assert await users.get_by_email("admin@example.com") is not None


@pytest.mark.parametrize("env", ["production", "development"])
async def test_the_example_password_never_reaches_production(
    session: AsyncSession, settings: Settings, monkeypatch: pytest.MonkeyPatch, env: str
) -> None:
    found = re.search(r"^SEED_ADMIN_PASSWORD=(.+)$", ENV_EXAMPLE.read_text("utf-8"), re.M)
    assert found is not None
    assert found.group(1) in KNOWN_ADMIN_PASSWORDS
    monkeypatch.setenv("SEED_ADMIN_PASSWORD", found.group(1))
    await _seed(session, settings.model_copy(update={"env": env}))
    made = await UserRepository(session).get_by_email(EMAIL) is not None
    assert made == (env == "development")
