"""wiki 서비스 테스트. 실제 Postgres 를 쓴다.

핵심은 트리와 제한이다. 트리가 틀리면 문서가 사라지고, 제한이 틀리면
"보이면 안 되는 게 보이는" 사고가 난다.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from uuid import UUID

import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ieum.core.attachments import Attachment, AttachmentService
from ieum.core.context import Actor
from ieum.core.exceptions import (
    ConflictError,
    NotFoundError,
    OptimisticLockError,
    PermissionDeniedError,
    ValidationError,
)
from ieum.core.ids import new_id
from ieum.core.markdown.anchors import Relocation
from ieum.core.outbox import OutboxEvent
from ieum.core.pagination import PageRequest
from ieum.core.permissions import PermissionService, Scope, set_permission_service
from ieum.core.storage import ObjectStore
from ieum.core.time import utcnow
from ieum.modules.identity.models import GroupMember, User, UserGroup
from ieum.modules.org.models import Role
from ieum.modules.org.repository import OrgPermissionResolver, RoleRepository
from ieum.modules.wiki import attachments as wiki_attachments
from ieum.modules.wiki import permissions as perms
from ieum.modules.wiki import service as service_module
from ieum.modules.wiki.models import Page, Space
from ieum.modules.wiki.portable import SKIPPED_MANIFEST
from ieum.modules.wiki.service import (
    NewPage,
    PageCommentService,
    PageRestrictionGuard,
    PageService,
    SpaceService,
)
from ieum.modules.wiki.slug import slugify, unique_slug


@pytest.fixture
def permissions() -> PermissionService:
    service = PermissionService(resolver=OrgPermissionResolver(), step_up_window_seconds=300)
    # 라우터 없이 서비스만 쓰는 테스트라 가드를 직접 꽂는다. main 이 하는 일과 같다.
    from ieum.modules.wiki.contracts import page_model

    service.register_guard(page_model(), PageRestrictionGuard())
    return service


@pytest_asyncio.fixture
async def user(session: AsyncSession) -> AsyncIterator[User]:
    row = User(email=f"u-{new_id()}@example.com", display_name="Writer", status="active")
    session.add(row)
    await session.flush()
    yield row


@pytest_asyncio.fixture
async def other(session: AsyncSession) -> AsyncIterator[User]:
    row = User(email=f"o-{new_id()}@example.com", display_name="Other", status="active")
    session.add(row)
    await session.flush()
    yield row


def actor_for(user: User, *, group_ids: frozenset[UUID] = frozenset()) -> Actor:
    return Actor(
        user_id=user.id,
        email=user.email,
        is_active=True,
        mfa_satisfied_at=utcnow(),
        group_ids=group_ids,
    )


async def grant(
    session: AsyncSession,
    *,
    principal_id: UUID,
    permissions_granted: tuple[str, ...],
    scope: Scope,
    principal_kind: str = "user",
) -> Role:
    repo = RoleRepository(session)
    role = Role(name=f"role-{new_id()}", scope_kind=scope.kind.value)
    repo.add(role)
    await session.flush()
    for permission in permissions_granted:
        repo.grant(role.id, permission)
    repo.assign(
        role_id=role.id, scope=scope, principal_kind=principal_kind, principal_id=principal_id
    )
    await session.flush()
    return role


@pytest_asyncio.fixture
async def space(session: AsyncSession) -> AsyncIterator[Space]:
    row = Space(key=f"S{new_id().hex[:6].upper()}", name="Docs")
    session.add(row)
    await session.flush()
    yield row


async def full_access(session: AsyncSession, user: User, space: Space) -> Actor:
    await grant(
        session,
        principal_id=user.id,
        permissions_granted=(
            perms.PAGE_VIEW,
            perms.PAGE_CREATE,
            perms.PAGE_EDIT,
            perms.PAGE_DELETE,
            perms.PAGE_MOVE,
            perms.PAGE_RESTRICT,
            perms.SPACE_ADMIN,
        ),
        scope=Scope.space(space.id),
    )
    return actor_for(user)


class TestSlug:
    @pytest.mark.parametrize(
        ("title", "expected"),
        [
            ("Deploy Runbook", "deploy-runbook"),
            ("  Spaces   Everywhere  ", "spaces-everywhere"),
            ("Slashes/And\\Things", "slashesandthings"),
            ("배포 절차", "배포-절차"),
            ("!!!", "untitled"),
            ("", "untitled"),
        ],
    )
    def test_slugify(self, title: str, expected: str) -> None:
        assert slugify(title) == expected

    def test_korean_is_kept_not_romanized(self) -> None:
        """로마자로 옮기면 원래 제목을 되짚을 수 없고 표기법마다 달라진다."""
        assert slugify("한글 제목") == "한글-제목"

    def test_nfd_and_nfc_give_the_same_slug(self) -> None:
        # macOS 는 자모를 분리해서 보낸다. 그대로 두면 눈에 같은 두 slug 이 갈린다.
        assert slugify("배포") == slugify("배포".encode().decode())

    def test_unique_slug_appends_a_number(self) -> None:
        assert unique_slug("deploy", {"deploy"}) == "deploy-2"
        assert unique_slug("deploy", {"deploy", "deploy-2"}) == "deploy-3"

    def test_unique_slug_respects_the_length_cap(self) -> None:
        base = "a" * 200
        result = unique_slug(base, {base})
        assert len(result) <= 200
        assert result.endswith("-2")


class TestSpaceCreation:
    async def test_requires_global_create_permission(
        self, session: AsyncSession, user: User, permissions: PermissionService
    ) -> None:
        with pytest.raises(PermissionDeniedError):
            await SpaceService(session, permissions).create(
                actor_for(user), key="ENG", name="Engineering"
            )

    async def test_normalizes_the_key(
        self, session: AsyncSession, user: User, permissions: PermissionService
    ) -> None:
        await grant(
            session,
            principal_id=user.id,
            permissions_granted=(perms.SPACE_CREATE,),
            scope=Scope.global_(),
        )
        space = await SpaceService(session, permissions).create(
            actor_for(user), key="  eng  ", name="  Engineering  "
        )
        assert (space.key, space.name) == ("ENG", "Engineering")

    @pytest.mark.parametrize("bad", ["e", "1ENG", "eng-1", "TOOOOOOOOOOOOOOOOOLONG", ""])
    async def test_rejects_bad_keys(
        self, session: AsyncSession, user: User, permissions: PermissionService, bad: str
    ) -> None:
        await grant(
            session,
            principal_id=user.id,
            permissions_granted=(perms.SPACE_CREATE,),
            scope=Scope.global_(),
        )
        with pytest.raises(ValidationError) as exc:
            await SpaceService(session, permissions).create(actor_for(user), key=bad, name="X")
        assert exc.value.code == "wiki.invalid_space_key"

    async def test_rejects_duplicate_key(
        self, session: AsyncSession, user: User, permissions: PermissionService
    ) -> None:
        await grant(
            session,
            principal_id=user.id,
            permissions_granted=(perms.SPACE_CREATE,),
            scope=Scope.global_(),
        )
        service = SpaceService(session, permissions)
        await service.create(actor_for(user), key="ENG", name="First")
        with pytest.raises(ConflictError) as exc:
            await service.create(actor_for(user), key="eng", name="Second")
        assert exc.value.code == "wiki.space_key_taken"

    async def test_lists_only_visible_spaces(
        self, session: AsyncSession, user: User, permissions: PermissionService
    ) -> None:
        seen = Space(key="SEEN", name="Visible")
        hidden = Space(key="HIDDEN", name="Hidden")
        session.add_all([seen, hidden])
        await session.flush()
        await grant(
            session,
            principal_id=user.id,
            permissions_granted=(perms.PAGE_VIEW,),
            scope=Scope.space(seen.id),
        )
        page = await SpaceService(session, permissions).list_for(
            actor_for(user), PageRequest(limit=50)
        )
        assert [s.key for s in page.items] == ["SEEN"]


class TestPageCreation:
    async def test_creates_a_draft_by_default(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        """쓰다 만 문서가 트리에 게시된 채로 뜨면 곤란하다."""
        actor = await full_access(session, user, space)
        view = await PageService(session, permissions).create(
            actor, NewPage(space_id=space.id, title="Deploy Runbook", body="# Hello")
        )
        assert view.page.status == "draft"
        assert view.page.current_version_id is None
        # 초안이어도 본문은 읽힌다 — 편집 화면이 이걸 연다.
        assert view.body.startswith("# Hello")

    async def test_publishes_when_asked(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        view = await PageService(session, permissions).create(
            actor, NewPage(space_id=space.id, title="Live", publish=True)
        )
        assert view.page.status == "published"
        assert view.page.current_version_id is not None

    async def test_path_follows_the_slug_chain(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        service = PageService(session, permissions)
        parent = await service.create(actor, NewPage(space_id=space.id, title="Deploy"))
        child = await service.create(
            actor,
            NewPage(space_id=space.id, title="Rollback", parent_id=parent.page.id),
        )
        assert (parent.page.path, child.page.path) == ("deploy", "deploy/rollback")

    async def test_same_title_gets_a_distinct_slug(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        """제목이 겹치는 건 흔한 일이다. 여기서 막으면 제목을 억지로 비튼다."""
        actor = await full_access(session, user, space)
        service = PageService(session, permissions)
        first = await service.create(actor, NewPage(space_id=space.id, title="Notes"))
        second = await service.create(actor, NewPage(space_id=space.id, title="Notes"))
        assert first.page.slug == "notes"
        assert second.page.slug == "notes-2"

    async def test_body_is_normalized_on_save(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        """정규화가 없으면 왕복마다 diff 가 오염돼 버전 비교가 쓸모없어진다."""
        actor = await full_access(session, user, space)
        view = await PageService(session, permissions).create(
            actor,
            NewPage(space_id=space.id, title="Messy", body="*   loose   \n*   list   "),
        )
        assert view.body == "- loose\n- list"

    async def test_requires_create_permission(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        await grant(
            session,
            principal_id=user.id,
            permissions_granted=(perms.PAGE_VIEW,),
            scope=Scope.space(space.id),
        )
        with pytest.raises(PermissionDeniedError):
            await PageService(session, permissions).create(
                actor_for(user), NewPage(space_id=space.id, title="Nope")
            )

    async def test_parent_from_another_space_rejected(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        elsewhere = Space(key="OTHER", name="Other")
        session.add(elsewhere)
        await session.flush()
        service = PageService(session, permissions)

        # 다른 스페이스에는 권한이 없어 서비스로 만들 수 없다. 행을 직접 넣는다.
        from ieum.modules.wiki.models import Page

        stray = Page(space_id=elsewhere.id, path="x", slug="x", title="X")
        session.add(stray)
        await session.flush()

        with pytest.raises(ValidationError) as exc:
            await service.create(
                actor, NewPage(space_id=space.id, title="Child", parent_id=stray.id)
            )
        assert exc.value.code == "wiki.parent_not_found"


class TestVersions:
    async def test_editing_creates_a_new_version(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        """판을 덮어쓰면 이력이 거짓말이 된다."""
        actor = await full_access(session, user, space)
        service = PageService(session, permissions)
        view = await service.create(
            actor, NewPage(space_id=space.id, title="Doc", body="first", publish=True)
        )
        await service.update(actor, view.page.id, body="second")

        history = await service.history(actor, view.page.id)
        assert [v.number for v in history] == [2, 1]
        assert [v.body for v in history] == ["second", "first"]

    async def test_no_new_version_when_nothing_changed(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        service = PageService(session, permissions)
        view = await service.create(
            actor, NewPage(space_id=space.id, title="Doc", body="same", publish=True)
        )
        await service.update(actor, view.page.id, body="same", title="Doc")
        assert len(await service.history(actor, view.page.id)) == 1

    async def test_published_page_shows_the_new_version(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        service = PageService(session, permissions)
        view = await service.create(
            actor, NewPage(space_id=space.id, title="Doc", body="v1", publish=True)
        )
        after = await service.update(actor, view.page.id, body="v2")
        assert after.body == "v2"
        assert after.current is not None
        assert after.current.number == 2

    async def test_restore_adds_a_version_instead_of_rewinding(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        """되감으면 그 사이 이력이 사라진다. 복원도 편집의 하나다."""
        actor = await full_access(session, user, space)
        service = PageService(session, permissions)
        view = await service.create(
            actor, NewPage(space_id=space.id, title="Doc", body="v1", publish=True)
        )
        await service.update(actor, view.page.id, body="v2")
        restored = await service.restore(actor, view.page.id, 1)

        assert restored.body == "v1"
        history = await service.history(actor, view.page.id)
        assert [v.number for v in history] == [3, 2, 1]
        assert history[0].message == "1판으로 복원"

    async def test_restore_unknown_version_is_not_found(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        service = PageService(session, permissions)
        view = await service.create(actor, NewPage(space_id=space.id, title="Doc"))
        with pytest.raises(NotFoundError):
            await service.restore(actor, view.page.id, 99)

    async def test_stale_version_conflicts(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        service = PageService(session, permissions)
        view = await service.create(actor, NewPage(space_id=space.id, title="Doc", body="a"))
        await service.update(actor, view.page.id, body="b")
        with pytest.raises(OptimisticLockError):
            await service.update(actor, view.page.id, body="c", expected_version=1)


class TestTree:
    async def test_tree_returns_the_whole_space(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        service = PageService(session, permissions)
        top = await service.create(actor, NewPage(space_id=space.id, title="Top"))
        await service.create(
            actor, NewPage(space_id=space.id, title="Under", parent_id=top.page.id)
        )
        rows = await service.tree(actor, space.id)
        assert {p.path for p in rows} == {"top", "top/under"}

    async def test_archived_pages_leave_the_tree(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        service = PageService(session, permissions)
        top = await service.create(actor, NewPage(space_id=space.id, title="Top"))
        child = await service.create(
            actor, NewPage(space_id=space.id, title="Under", parent_id=top.page.id)
        )
        await service.archive(actor, top.page.id)

        assert await service.tree(actor, space.id) == []
        # 후손도 함께 간다 — 부모 없는 문서를 남기지 않는다.
        reloaded = await service.get(actor, child.page.id)
        assert reloaded.page.archived_at is not None

    async def test_move_rewrites_descendant_paths(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        service = PageService(session, permissions)
        a = await service.create(actor, NewPage(space_id=space.id, title="A"))
        b = await service.create(actor, NewPage(space_id=space.id, title="B"))
        child = await service.create(
            actor, NewPage(space_id=space.id, title="Child", parent_id=a.page.id)
        )
        grandchild = await service.create(
            actor, NewPage(space_id=space.id, title="Grand", parent_id=child.page.id)
        )

        await service.move(actor, child.page.id, new_parent_id=b.page.id)

        assert (await service.get(actor, child.page.id)).page.path == "b/child"
        # 후손 경로도 따라온다. 안 따라오면 트리가 끊긴다.
        assert (await service.get(actor, grandchild.page.id)).page.path == "b/child/grand"

    async def test_move_to_root(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        service = PageService(session, permissions)
        parent = await service.create(actor, NewPage(space_id=space.id, title="Parent"))
        child = await service.create(
            actor, NewPage(space_id=space.id, title="Child", parent_id=parent.page.id)
        )
        moved = await service.move(actor, child.page.id, new_parent_id=None)
        assert (moved.page.path, moved.page.parent_id) == ("child", None)

    async def test_cannot_move_into_self(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        service = PageService(session, permissions)
        page = await service.create(actor, NewPage(space_id=space.id, title="A"))
        with pytest.raises(ValidationError) as exc:
            await service.move(actor, page.page.id, new_parent_id=page.page.id)
        assert exc.value.code == "wiki.move_into_self"

    async def test_cannot_move_into_own_descendant(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        """후손 아래로 옮기면 트리가 끊긴 고리가 된다."""
        actor = await full_access(session, user, space)
        service = PageService(session, permissions)
        top = await service.create(actor, NewPage(space_id=space.id, title="Top"))
        child = await service.create(
            actor, NewPage(space_id=space.id, title="Child", parent_id=top.page.id)
        )
        with pytest.raises(ValidationError) as exc:
            await service.move(actor, top.page.id, new_parent_id=child.page.id)
        assert exc.value.code == "wiki.move_into_descendant"

    async def test_move_resolves_slug_collision(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        service = PageService(session, permissions)
        target = await service.create(actor, NewPage(space_id=space.id, title="Target"))
        await service.create(
            actor, NewPage(space_id=space.id, title="Notes", parent_id=target.page.id)
        )
        loose = await service.create(actor, NewPage(space_id=space.id, title="Notes"))

        moved = await service.move(actor, loose.page.id, new_parent_id=target.page.id)
        assert moved.page.path == "target/notes-2"

    async def test_move_needs_move_permission_not_just_edit(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        other: User,
        space: Space,
    ) -> None:
        """편집자에게 구조 변경까지 자동으로 주면 실수 한 번이 넓게 퍼진다."""
        owner = await full_access(session, user, space)
        service = PageService(session, permissions)
        page = await service.create(owner, NewPage(space_id=space.id, title="A"))

        await grant(
            session,
            principal_id=other.id,
            permissions_granted=(perms.PAGE_VIEW, perms.PAGE_EDIT),
            scope=Scope.space(space.id),
        )
        with pytest.raises(PermissionDeniedError):
            await service.move(actor_for(other), page.page.id, new_parent_id=None)


class TestConcurrentMoves:
    """**두 사람이 동시에 A 를 B 아래로, B 를 A 아래로 옮기면 고리가 생겼다.**

    "후손 아래로는 못 간다" 는 검사는 그 순간 읽은 경로를 믿는다. 두 이동이
    서로의 옛 경로를 보고 둘 다 통과하면 A 의 부모는 B, B 의 부모는 A 가 되고,
    그 가지는 트리 어디에서도 안 보인다. 롤백 세션 하나로는 두 트랜잭션을 만들
    수 없어서 실제로 커밋하고, 끝나면 스페이스째 치운다.
    """

    @pytest.mark.integration
    async def test_the_second_move_sees_the_first_and_is_refused(
        self, engine: object, permissions: PermissionService
    ) -> None:
        from sqlalchemy import delete
        from sqlalchemy.ext.asyncio import async_sessionmaker

        from ieum.modules.wiki.models import Page

        factory = async_sessionmaker(bind=engine, expire_on_commit=False)  # type: ignore[arg-type]
        async with factory() as setup:
            mover = User(email=f"m-{new_id()}@example.com", display_name="Mover", status="active")
            room = Space(key=f"M{new_id().hex[-6:].upper()}", name="Moves")
            setup.add_all([mover, room])
            await setup.flush()
            role = await grant(
                setup,
                principal_id=mover.id,
                permissions_granted=(perms.PAGE_VIEW, perms.PAGE_EDIT, perms.PAGE_MOVE),
                scope=Scope.space(room.id),
            )
            a = Page(space_id=room.id, path="a", slug="a", title="A")
            b = Page(space_id=room.id, path="b", slug="b", title="B")
            setup.add_all([a, b])
            await setup.commit()
        actor = actor_for(mover)

        try:
            async with factory() as first, factory() as second:
                await PageService(first, permissions).move(actor, a.id, new_parent_id=b.id)
                # 첫째는 아직 커밋하지 않았다. 둘째가 반대 방향으로 옮긴다.
                racing = asyncio.create_task(
                    PageService(second, permissions).move(actor, b.id, new_parent_id=a.id)
                )
                # 줄을 세우면 둘째는 첫째의 커밋을 기다린다. 안 세우면 곧바로
                # 끝난다 — 옛 경로를 보고 통과한 것이다.
                await asyncio.wait({racing}, timeout=0.5)
                await first.commit()
                with pytest.raises(ValidationError) as exc:
                    await racing
                assert exc.value.code == "wiki.move_into_descendant"
                await second.rollback()

            async with factory() as check:
                rows = {
                    row.id: row
                    for row in (await check.execute(select(Page).where(Page.space_id == room.id)))
                    .scalars()
                    .all()
                }
            # 트리는 하나다: B 가 뿌리이고 A 가 그 아래다.
            assert (rows[b.id].parent_id, rows[b.id].path) == (None, "b")
            assert (rows[a.id].parent_id, rows[a.id].path) == (b.id, "b/a")
        finally:
            async with factory() as cleanup:
                await cleanup.execute(delete(Space).where(Space.id == room.id))
                await cleanup.execute(delete(Role).where(Role.id == role.id))
                await cleanup.execute(delete(User).where(User.id == mover.id))
                await cleanup.commit()


class TestCreatingWhileTheTreeMoves:
    """**만들기도 이동과 줄을 선다.** 부모의 옛 경로로 만들어진 문서는 부모가
    제한된 가지로 옮겨 가도 옛 자리에 남아, 제한이 안 걸린 채 모두에게 보였다."""

    @pytest_asyncio.fixture
    async def committed(
        self, engine: object, permissions: PermissionService
    ) -> AsyncIterator[tuple[async_sessionmaker[AsyncSession], Actor, Space]]:
        """두 트랜잭션이 필요하므로 진짜로 커밋하고 끝나면 치운다."""
        factory = async_sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)  # type: ignore[call-overload]
        async with factory() as setup:
            writer = User(email=f"w-{new_id()}@example.com", display_name="W", status="active")
            room = Space(key=f"C{new_id().hex[-6:].upper()}", name="Creates")
            setup.add_all([writer, room])
            await setup.flush()
            role = await grant(
                setup,
                principal_id=writer.id,
                permissions_granted=(
                    perms.PAGE_VIEW,
                    perms.PAGE_CREATE,
                    perms.PAGE_EDIT,
                    perms.PAGE_MOVE,
                    perms.PAGE_DELETE,
                    perms.PAGE_RESTRICT,
                ),
                scope=Scope.space(room.id),
            )
            await setup.commit()
        try:
            yield factory, actor_for(writer), room
        finally:
            async with factory() as cleanup:
                await cleanup.execute(delete(Space).where(Space.id == room.id))
                await cleanup.execute(delete(Role).where(Role.id == role.id))
                await cleanup.execute(delete(User).where(User.id == writer.id))
                await cleanup.commit()

    @pytest.mark.integration
    async def test_the_child_lands_under_the_moved_parent(
        self,
        committed: tuple[async_sessionmaker[AsyncSession], Actor, Space],
        permissions: PermissionService,
    ) -> None:
        factory, actor, room = committed
        async with factory() as setup:
            service = PageService(setup, permissions)
            parent = (await service.create(actor, NewPage(space_id=room.id, title="A"))).page
            vault = (await service.create(actor, NewPage(space_id=room.id, title="Vault"))).page
            await setup.commit()

        async with factory() as mover, factory() as maker:
            # 만드는 쪽 세션은 옮기기 전의 부모를 이미 들고 있다.
            assert (await maker.get(Page, parent.id)) is not None
            await PageService(mover, permissions).move(actor, parent.id, new_parent_id=vault.id)
            making = asyncio.create_task(
                PageService(maker, permissions).create(
                    actor, NewPage(space_id=room.id, title="Child", parent_id=parent.id)
                )
            )
            await asyncio.wait({making}, timeout=0.5)
            await mover.commit()
            child = (await making).page
            await maker.commit()
        assert child.path == "vault/a/child"

    @pytest.mark.integration
    async def test_nothing_is_made_under_a_parent_that_just_went_to_the_trash(
        self,
        committed: tuple[async_sessionmaker[AsyncSession], Actor, Space],
        permissions: PermissionService,
    ) -> None:
        factory, actor, room = committed
        async with factory() as setup:
            parent = (
                await PageService(setup, permissions).create(
                    actor, NewPage(space_id=room.id, title="A")
                )
            ).page
            await setup.commit()

        async with factory() as remover, factory() as maker:
            assert (await maker.get(Page, parent.id)) is not None
            await PageService(remover, permissions).archive(actor, parent.id)
            making = asyncio.create_task(
                PageService(maker, permissions).create(
                    actor, NewPage(space_id=room.id, title="Child", parent_id=parent.id)
                )
            )
            await asyncio.wait({making}, timeout=0.5)
            await remover.commit()
            with pytest.raises(ValidationError) as exc:
                await making
            await maker.rollback()
        assert exc.value.code == "wiki.parent_not_found"


class TestRestrictions:
    async def test_view_restriction_hides_the_page(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        other: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        service = PageService(session, permissions)
        page = await service.create(actor, NewPage(space_id=space.id, title="Secret"))
        await service.set_restrictions(
            actor, page.page.id, mode="view", principals=[("user", user.id)]
        )

        await grant(
            session,
            principal_id=other.id,
            permissions_granted=(perms.PAGE_VIEW,),
            scope=Scope.space(space.id),
        )
        with pytest.raises(PermissionDeniedError):
            await service.get(actor_for(other), page.page.id)
        # 지정된 사람은 그대로 본다.
        assert (await service.get(actor, page.page.id)).page.id == page.page.id

    async def test_restriction_is_inherited_by_descendants(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        other: User,
        space: Space,
    ) -> None:
        """상위를 못 보면 그 아래도 못 본다. 아니면 링크만 알면 안쪽이 열린다."""
        actor = await full_access(session, user, space)
        service = PageService(session, permissions)
        top = await service.create(actor, NewPage(space_id=space.id, title="Locked"))
        child = await service.create(
            actor, NewPage(space_id=space.id, title="Inside", parent_id=top.page.id)
        )
        await service.set_restrictions(
            actor, top.page.id, mode="view", principals=[("user", user.id)]
        )

        await grant(
            session,
            principal_id=other.id,
            permissions_granted=(perms.PAGE_VIEW,),
            scope=Scope.space(space.id),
        )
        with pytest.raises(PermissionDeniedError):
            await service.get(actor_for(other), child.page.id)

    async def test_restricted_branch_disappears_from_the_tree(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        other: User,
        space: Space,
    ) -> None:
        """제목만 보여도 정보가 샌다."""
        actor = await full_access(session, user, space)
        service = PageService(session, permissions)
        public = await service.create(actor, NewPage(space_id=space.id, title="Public"))
        locked = await service.create(actor, NewPage(space_id=space.id, title="Locked"))
        await service.create(
            actor, NewPage(space_id=space.id, title="Inside", parent_id=locked.page.id)
        )
        await service.set_restrictions(
            actor, locked.page.id, mode="view", principals=[("user", user.id)]
        )

        await grant(
            session,
            principal_id=other.id,
            permissions_granted=(perms.PAGE_VIEW,),
            scope=Scope.space(space.id),
        )
        rows = await service.tree(actor_for(other), space.id)
        assert {p.path for p in rows} == {public.page.path}

    async def test_group_membership_satisfies_a_restriction(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        other: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        service = PageService(session, permissions)
        page = await service.create(actor, NewPage(space_id=space.id, title="Team only"))

        group = UserGroup(name=f"g-{new_id()}")
        session.add(group)
        await session.flush()
        session.add(GroupMember(group_id=group.id, user_id=other.id))
        await session.flush()

        await service.set_restrictions(
            actor, page.page.id, mode="view", principals=[("group", group.id)]
        )
        await grant(
            session,
            principal_id=other.id,
            permissions_granted=(perms.PAGE_VIEW,),
            scope=Scope.space(space.id),
        )
        seen = await service.get(actor_for(other, group_ids=frozenset({group.id})), page.page.id)
        assert seen.page.id == page.page.id

    async def test_edit_restriction_blocks_editing_but_not_reading(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        other: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        service = PageService(session, permissions)
        page = await service.create(actor, NewPage(space_id=space.id, title="Read only"))
        await service.set_restrictions(
            actor, page.page.id, mode="edit", principals=[("user", user.id)]
        )

        await grant(
            session,
            principal_id=other.id,
            permissions_granted=(perms.PAGE_VIEW, perms.PAGE_EDIT),
            scope=Scope.space(space.id),
        )
        # 읽기는 된다.
        assert (await service.get(actor_for(other), page.page.id)).page.id == page.page.id
        with pytest.raises(PermissionDeniedError):
            await service.update(actor_for(other), page.page.id, body="nope")

    async def test_clearing_restrictions_reopens_the_page(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        other: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        service = PageService(session, permissions)
        page = await service.create(actor, NewPage(space_id=space.id, title="Toggle"))
        await service.set_restrictions(
            actor, page.page.id, mode="view", principals=[("user", user.id)]
        )
        await service.set_restrictions(actor, page.page.id, mode="view", principals=[])

        await grant(
            session,
            principal_id=other.id,
            permissions_granted=(perms.PAGE_VIEW,),
            scope=Scope.space(space.id),
        )
        assert (await service.get(actor_for(other), page.page.id)).page.id == page.page.id

    async def test_setting_restrictions_needs_the_restrict_permission(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        other: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        service = PageService(session, permissions)
        page = await service.create(actor, NewPage(space_id=space.id, title="A"))

        await grant(
            session,
            principal_id=other.id,
            permissions_granted=(perms.PAGE_VIEW, perms.PAGE_EDIT),
            scope=Scope.space(space.id),
        )
        with pytest.raises(PermissionDeniedError):
            await service.set_restrictions(
                actor_for(other), page.page.id, mode="view", principals=[("user", other.id)]
            )


class TestLabels:
    async def test_labels_are_normalized_and_deduped(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        view = await PageService(session, permissions).create(
            actor,
            NewPage(space_id=space.id, title="Doc", labels=["Runbook", "  deploy ", "runbook"]),
        )
        assert view.labels == ["deploy", "runbook"]

    async def test_too_many_labels_rejected(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        with pytest.raises(ValidationError) as exc:
            await PageService(session, permissions).create(
                actor,
                NewPage(space_id=space.id, title="Doc", labels=[f"l{i}" for i in range(31)]),
            )
        assert exc.value.code == "wiki.too_many_labels"


class TestSpaceHome:
    async def test_home_page_must_be_in_the_space(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        elsewhere = Space(key="OTHER2", name="Other")
        session.add(elsewhere)
        await session.flush()

        from ieum.modules.wiki.models import Page

        stray = Page(space_id=elsewhere.id, path="x", slug="x", title="X")
        session.add(stray)
        await session.flush()

        with pytest.raises(ValidationError) as exc:
            await SpaceService(session, permissions).update(actor, space.id, home_page_id=stray.id)
        assert exc.value.code == "wiki.home_page_not_in_space"

    async def test_home_page_can_be_set_and_cleared(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        page = await PageService(session, permissions).create(
            actor, NewPage(space_id=space.id, title="Home", publish=True)
        )
        spaces = SpaceService(session, permissions)
        updated = await spaces.update(actor, space.id, home_page_id=page.page.id)
        assert updated.home_page_id == page.page.id
        cleared = await spaces.update(actor, space.id, clear_home_page=True)
        assert cleared.home_page_id is None


class TestChangeEvents:
    """문서가 바뀌면 아웃박스에 사건이 남는다.

    남지 않으면 아무에게도 알려지지 않는다 — 그게 M2 까지 이 모듈의 상태였다.
    """

    async def _types(self, session: AsyncSession) -> list[str]:
        await session.flush()
        rows = await session.execute(
            select(OutboxEvent).where(OutboxEvent.aggregate_type == "page")
        )
        return [row.event_type for row in rows.scalars().all()]

    async def test_published_page_announces_itself(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        await PageService(session, permissions).create(
            actor, NewPage(space_id=space.id, title="Runbook", body="본문", publish=True)
        )
        assert await self._types(session) == ["wiki.page.published"]

    async def test_empty_page_is_not_news_yet(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        """만들기는 제목만 받는다. 거기서 알리면 문서 하나에 알림이 둘 간다.

        사람이 한 일은 "문서를 썼다" 하나인데, 화면의 두 단계가 그대로 알림
        두 개가 되면 워처는 곧 알림을 끈다.
        """
        actor = await full_access(session, user, space)
        pages = PageService(session, permissions)
        view = await pages.create(actor, NewPage(space_id=space.id, title="Runbook", publish=True))
        assert await self._types(session) == []

        await pages.update(actor, view.page.id, body="이제 본문이 있다")
        assert await self._types(session) == ["wiki.page.published"]

        await pages.update(actor, view.page.id, body="고쳤다")
        assert await self._types(session) == ["wiki.page.published", "wiki.page.updated"]

    async def test_draft_stays_quiet(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        """아직 아무에게도 보이지 않는 글이다. 알리면 초안이 아니다."""
        actor = await full_access(session, user, space)
        await PageService(session, permissions).create(
            actor, NewPage(space_id=space.id, title="Draft", body="본문")
        )
        assert await self._types(session) == []

    async def test_publishing_a_draft_is_the_first_news(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        """초안이 게시되는 순간이 "새 문서" 다. 수정이라고 하면 거짓말이다."""
        actor = await full_access(session, user, space)
        pages = PageService(session, permissions)
        view = await pages.create(actor, NewPage(space_id=space.id, title="Draft", body="본문"))
        await pages.update(actor, view.page.id, body="고친 본문", publish=True)
        assert await self._types(session) == ["wiki.page.published"]

    async def test_editing_a_published_page_says_updated(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        pages = PageService(session, permissions)
        view = await pages.create(
            actor, NewPage(space_id=space.id, title="Runbook", body="본문", publish=True)
        )
        await pages.update(actor, view.page.id, body="고친 본문", message="오타")
        assert await self._types(session) == ["wiki.page.published", "wiki.page.updated"]

    async def test_payload_carries_the_address(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        """notify 는 문서를 되짚어 읽지 않는다. 링크에 필요한 것을 실어 보낸다."""
        actor = await full_access(session, user, space)
        await PageService(session, permissions).create(
            actor, NewPage(space_id=space.id, title="Runbook", body="본문", publish=True)
        )
        await session.flush()
        rows = await session.execute(
            select(OutboxEvent).where(OutboxEvent.aggregate_type == "page")
        )
        payload = rows.scalars().one().payload
        assert payload["space_key"] == space.key
        assert payload["path"] == "runbook"
        assert payload["title"] == "Runbook"
        assert payload["actor_id"] == str(user.id)

    async def test_restore_counts_as_an_edit(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        pages = PageService(session, permissions)
        view = await pages.create(
            actor, NewPage(space_id=space.id, title="Runbook", body="처음", publish=True)
        )
        await pages.update(actor, view.page.id, body="두 번째")
        await pages.restore(actor, view.page.id, 1)
        assert await self._types(session) == [
            "wiki.page.published",
            "wiki.page.updated",
            "wiki.page.updated",
        ]

    async def test_comment_announces_itself(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        await grant(
            session,
            principal_id=user.id,
            permissions_granted=(perms.COMMENT_ADD,),
            scope=Scope.space(space.id),
        )
        view = await PageService(session, permissions).create(
            actor, NewPage(space_id=space.id, title="Runbook", body="본문", publish=True)
        )
        await PageCommentService(session, permissions).add(actor, view.page.id, body="확인 부탁")
        assert await self._types(session) == ["wiki.page.published", "wiki.page.commented"]

    async def test_mention_must_be_allowed_to_see_the_page(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        other: User,
        space: Space,
    ) -> None:
        """볼 수 없는 사람을 멘션해도 알림 대상이 되면 안 된다.

        notify 는 문서 제한을 못 본다. 거르지 않으면 아무나 멘션해서 제한된
        문서의 제목을 알림으로 흘릴 수 있다.
        """
        actor = await full_access(session, user, space)
        body = f"[@남](user:{other.id}) 확인 부탁"
        await PageService(session, permissions).create(
            actor, NewPage(space_id=space.id, title="Runbook", body=body, publish=True)
        )
        await session.flush()
        rows = await session.execute(
            select(OutboxEvent).where(OutboxEvent.aggregate_type == "page")
        )
        assert rows.scalars().one().payload["mentioned_ids"] == []


class TestBlog:
    """스페이스 블로그 (B13).

    날짜순으로 흐르는 글이라 트리에 안 들어간다. 나머지(버전·코멘트·검색·
    권한)는 문서와 완전히 같아야 한다 — 그래서 별도 표를 만들지 않았다.
    """

    async def test_post_is_not_in_the_tree(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        pages = PageService(session, permissions)
        await pages.create(actor, NewPage(space_id=space.id, title="Runbook", publish=True))
        await pages.create(
            actor, NewPage(space_id=space.id, title="릴리스 노트", kind="blog", publish=True)
        )

        tree = await pages.tree(actor, space.id)
        assert [node.title for node in tree] == ["Runbook"]

    async def test_posts_are_newest_first(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        pages = PageService(session, permissions)
        for title in ("첫 글", "둘째 글", "셋째 글"):
            await pages.create(
                actor, NewPage(space_id=space.id, title=title, kind="blog", publish=True)
            )

        posts, total = await pages.posts(actor, space.id, limit=10, offset=0)
        assert total == 3
        assert [view.page.title for view in posts] == ["셋째 글", "둘째 글", "첫 글"]

    async def test_draft_post_is_not_listed(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        """쓰다 만 글이 블로그에 뜨면 곤란하다."""
        actor = await full_access(session, user, space)
        pages = PageService(session, permissions)
        await pages.create(actor, NewPage(space_id=space.id, title="초안", kind="blog"))
        posts, total = await pages.posts(actor, space.id, limit=10, offset=0)
        assert posts == [] and total == 0

    async def test_address_does_not_collide_with_a_page(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        """같은 이름의 문서와 글이 함께 있을 수 있어야 한다. 주소가 다르다."""
        actor = await full_access(session, user, space)
        pages = PageService(session, permissions)
        page = await pages.create(actor, NewPage(space_id=space.id, title="Runbook", publish=True))
        post = await pages.create(
            actor, NewPage(space_id=space.id, title="Runbook", kind="blog", publish=True)
        )
        assert page.page.path == "runbook"
        assert post.page.path == "blog/runbook"

    async def test_two_posts_with_the_same_title(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        pages = PageService(session, permissions)
        first = await pages.create(
            actor, NewPage(space_id=space.id, title="주간 소식", kind="blog", publish=True)
        )
        second = await pages.create(
            actor, NewPage(space_id=space.id, title="주간 소식", kind="blog", publish=True)
        )
        assert first.page.path != second.page.path

    async def test_unknown_kind_is_rejected(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        with pytest.raises(ValidationError) as exc:
            await PageService(session, permissions).create(
                actor, NewPage(space_id=space.id, title="X", kind="tweet")
            )
        assert exc.value.code == "wiki.page_kind_invalid"

    async def test_post_survives_export_and_import(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        """내보낸 묶음을 다시 올리면 글은 글로 돌아와야 한다.

        안 그러면 내보내기 한 번에 블로그가 통째로 트리 문서가 된다
        (wiki-markdown.md 8절 라운드트립 계약).
        """
        actor = await full_access(session, user, space)
        pages = PageService(session, permissions)
        await pages.create(
            actor,
            NewPage(
                space_id=space.id,
                title="릴리스 노트",
                body="새 판이 나왔다",
                kind="blog",
                publish=True,
            ),
        )
        archive = await pages.export_space(actor, space.id)

        other = Space(key=f"T{new_id().hex[:6].upper()}", name="Copy")
        session.add(other)
        await session.flush()
        target = await full_access(session, user, other)
        restored = await pages.import_archive(target, space_id=other.id, data=archive)

        assert [view.page.kind for view in restored] == ["blog"]
        assert restored[0].page.path == "blog/릴리스-노트"

    async def test_a_post_can_be_commented_like_any_page(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        """별도 표를 만들지 않은 이유가 이것이다."""
        actor = await full_access(session, user, space)
        await grant(
            session,
            principal_id=user.id,
            permissions_granted=(perms.COMMENT_ADD,),
            scope=Scope.space(space.id),
        )
        post = await PageService(session, permissions).create(
            actor,
            NewPage(space_id=space.id, title="공지", body="읽어 주세요", kind="blog", publish=True),
        )
        comment = await PageCommentService(session, permissions).add(
            actor, post.page.id, body="확인했습니다"
        )
        assert comment.comment.page_id == post.page.id


@pytest.fixture
def page_attachments(permissions: PermissionService) -> None:
    """문서 첨부의 권한 리졸버. main 이 기동할 때 하는 일과 같다.

    리졸버는 전역 권한 서비스를 본다(core 는 어느 모듈이 첨부를 쓰는지 모른다).
    라우터 없이 서비스만 쓰는 테스트라 여기서 직접 꽂는다.
    """
    wiki_attachments.install()
    set_permission_service(permissions)


class TestImportedAssets:
    """ZIP 안의 그림을 첨부로 흡수한다.

    안 하면 `![그림](images/a.png)` 이 통째로 깨진 링크가 된다 — 올린 사람은
    ZIP 에 그림을 같이 넣었는데도.
    """

    @staticmethod
    def _zip(files: dict[str, bytes]) -> bytes:
        import io
        import zipfile

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            for path, body in files.items():
                archive.writestr(path, body)
        return buffer.getvalue()

    async def _attachments(self, session: AsyncSession, page_id: UUID) -> list[Attachment]:
        rows = await session.execute(select(Attachment).where(Attachment.owner_id == page_id))
        return list(rows.scalars().all())

    async def test_relative_image_becomes_an_attachment(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
        ready_store: ObjectStore,
        page_attachments: None,
    ) -> None:
        actor = await full_access(session, user, space)
        data = self._zip(
            {
                "docs/guide.md": "# 안내\n\n![그림](images/a.png)\n".encode(),
                "docs/images/a.png": b"\x89PNG\r\n\x1a\n" + b"0" * 32,
            }
        )
        views = await PageService(session, permissions, store=ready_store).import_archive(
            actor, space_id=space.id, data=data
        )
        page = views[0].page

        rows = await self._attachments(session, page.id)
        assert [row.filename for row in rows] == ["a.png"]
        assert rows[0].mime == "image/png"

        fresh = await PageService(session, permissions).get(actor, page.id)
        assert f"attachment:{rows[0].id}/a.png" in fresh.body
        assert "images/a.png" not in fresh.body

    async def test_only_referenced_files_are_absorbed(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
        ready_store: ObjectStore,
        page_attachments: None,
    ) -> None:
        """묶음에 딸려 온 `.DS_Store` 까지 첨부가 되면 안 된다."""
        actor = await full_access(session, user, space)
        data = self._zip(
            {
                "guide.md": "![그림](a.png)".encode(),
                "a.png": b"\x89PNG" + b"0" * 16,
                "unused.png": b"\x89PNG" + b"0" * 16,
                ".DS_Store": b"junk",
            }
        )
        views = await PageService(session, permissions, store=ready_store).import_archive(
            actor, space_id=space.id, data=data
        )
        rows = await self._attachments(session, views[0].page.id)
        assert [row.filename for row in rows] == ["a.png"]

    async def test_missing_file_is_left_alone(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
        ready_store: ObjectStore,
        page_attachments: None,
    ) -> None:
        """조용히 지우면 무엇이 있었는지도 사라진다. 깨진 링크가 낫다."""
        actor = await full_access(session, user, space)
        data = self._zip({"guide.md": "![없는 그림](images/gone.png)".encode()})
        views = await PageService(session, permissions, store=ready_store).import_archive(
            actor, space_id=space.id, data=data
        )
        assert "images/gone.png" in views[0].body
        assert await self._attachments(session, views[0].page.id) == []

    async def test_absorption_makes_no_second_version(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
        ready_store: ObjectStore,
        page_attachments: None,
    ) -> None:
        """올리자마자 이력이 두 줄이면, 첫 줄은 아무도 못 본 깨진 판이다."""
        actor = await full_access(session, user, space)
        data = self._zip({"guide.md": "![그림](a.png)".encode(), "a.png": b"\x89PNG" + b"0" * 16})
        views = await PageService(session, permissions, store=ready_store).import_archive(
            actor, space_id=space.id, data=data
        )
        history = await PageService(session, permissions).history(actor, views[0].page.id)
        assert len(history) == 1

    async def test_without_a_store_the_link_stays(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
        page_attachments: None,
    ) -> None:
        """스토리지가 없으면 손대지 않는다. 링크를 지우는 것보다 낫다."""
        actor = await full_access(session, user, space)
        data = self._zip({"guide.md": "![그림](a.png)".encode(), "a.png": b"\x89PNG" + b"0" * 16})
        views = await PageService(session, permissions).import_archive(
            actor, space_id=space.id, data=data
        )
        assert "a.png" in views[0].body


class TestExportedAssets:
    """내보낸 묶음에 첨부가 함께 담긴다.

    안 담으면 내보내기가 이 서버에 묶인다 — 옮긴 쪽에서 그림이 전부 깨진 채로.
    담고 나면 상대 경로가 되고, 다시 올릴 때 임포트가 도로 흡수한다(왕복).
    """

    @staticmethod
    def _members(archive: bytes) -> dict[str, bytes]:
        import io
        import zipfile

        with zipfile.ZipFile(io.BytesIO(archive)) as zf:
            return {name: zf.read(name) for name in zf.namelist()}

    @staticmethod
    def _names(archive: bytes) -> list[str]:
        """중복까지 보이는 목록. dict 로 접으면 같은 이름 둘이 하나로 보인다."""
        import io
        import zipfile

        with zipfile.ZipFile(io.BytesIO(archive)) as zf:
            return zf.namelist()

    async def _page_with_image(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        actor: Actor,
        space: Space,
        store: ObjectStore,
        *,
        title: str = "안내",
        data: bytes = b"\x89PNG\r\n\x1a\n" + b"0" * 32,
    ) -> Attachment:
        pages = PageService(session, permissions, store=store)
        view = await pages.create(actor, NewPage(space_id=space.id, title=title, publish=True))
        row = await AttachmentService(session, store).ingest(
            actor,
            owner_type=wiki_attachments.OWNER_PAGE,
            owner_id=view.page.id,
            filename="a.png",
            mime="image/png",
            data=data,
        )
        await pages.update(actor, view.page.id, body=f"![그림](attachment:{row.id}/a.png)")
        return row

    async def test_attachment_travels_with_the_document(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
        ready_store: ObjectStore,
        page_attachments: None,
    ) -> None:
        actor = await full_access(session, user, space)
        blob = b"\x89PNG\r\n\x1a\n" + b"pixels"
        row = await self._page_with_image(
            session, permissions, actor, space, ready_store, data=blob
        )

        archive = await PageService(session, permissions, store=ready_store).export_space(
            actor, space.id
        )
        members = self._members(archive)

        # 문서 옆 폴더에 둔다. id 를 한 겹 끼워 같은 이름끼리 덮어쓰지 않게.
        assert members[f"안내.assets/{row.id}/a.png"] == blob
        # 본문은 상대 경로로 돌아온다 — 서명된 주소도, 스킴도 아니다.
        assert f"](안내.assets/{row.id}/a.png)" in members["안내.md"].decode()
        assert "attachment:" not in members["안내.md"].decode()

    async def test_nested_document_keeps_the_link_relative(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
        ready_store: ObjectStore,
        page_attachments: None,
    ) -> None:
        """`docs/guide.md` 의 첨부는 `docs/guide.assets/…` 에. 상대 경로는
        `guide.assets/…` 여야 한다 — 문서 위치를 기준으로 풀리기 때문이다."""
        actor = await full_access(session, user, space)
        pages = PageService(session, permissions, store=ready_store)
        parent = await pages.create(actor, NewPage(space_id=space.id, title="docs", publish=True))
        child = await pages.create(
            actor,
            NewPage(space_id=space.id, title="guide", parent_id=parent.page.id, publish=True),
        )
        row = await AttachmentService(session, ready_store).ingest(
            actor,
            owner_type=wiki_attachments.OWNER_PAGE,
            owner_id=child.page.id,
            filename="a.png",
            mime="image/png",
            data=b"\x89PNG" + b"0" * 16,
        )
        await pages.update(actor, child.page.id, body=f"![그림](attachment:{row.id}/a.png)")

        members = self._members(await pages.export_space(actor, space.id))
        assert f"docs/guide.assets/{row.id}/a.png" in members
        assert f"](guide.assets/{row.id}/a.png)" in members["docs/guide.md"].decode()

    async def test_export_then_import_restores_the_attachment(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
        ready_store: ObjectStore,
        page_attachments: None,
    ) -> None:
        """왕복이 닫힌다. 여기가 안 닫히면 옮길 때마다 그림을 잃는다."""
        actor = await full_access(session, user, space)
        blob = b"\x89PNG\r\n\x1a\n" + b"round-trip"
        row = await self._page_with_image(
            session, permissions, actor, space, ready_store, data=blob
        )
        pages = PageService(session, permissions, store=ready_store)
        archive = await pages.export_space(actor, space.id)

        other = Space(key=f"T{new_id().hex[:6].upper()}", name="Copy")
        session.add(other)
        await session.flush()
        target = await full_access(session, user, other)
        restored = await pages.import_archive(target, space_id=other.id, data=archive)

        rows = (
            (
                await session.execute(
                    select(Attachment).where(Attachment.owner_id == restored[0].page.id)
                )
            )
            .scalars()
            .all()
        )
        assert [r.filename for r in rows] == ["a.png"]
        assert rows[0].id != row.id
        assert await ready_store.get(rows[0].storage_key) == blob
        assert f"attachment:{rows[0].id}/a.png" in restored[0].body

    async def test_oversized_attachment_is_skipped_and_listed(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
        ready_store: ObjectStore,
        page_attachments: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """조용히 빠지면 옮긴 쪽에서 영영 모른다. 본문도 손대지 않는다 —
        주소만 바꿔 놓고 파일을 안 담으면 깨진 링크가 된다."""
        monkeypatch.setattr(service_module, "MAX_EXPORT_ASSET_BYTES", 8)
        actor = await full_access(session, user, space)
        row = await self._page_with_image(
            session, permissions, actor, space, ready_store, data=b"\x89PNG" + b"0" * 64
        )

        members = self._members(
            await PageService(session, permissions, store=ready_store).export_space(actor, space.id)
        )
        assert not any(name.endswith("a.png") for name in members)
        manifest = members[SKIPPED_MANIFEST].decode()
        assert f"attachment:{row.id}/a.png" in manifest
        assert "안내.md" in manifest
        assert f"attachment:{row.id}/a.png" in members["안내.md"].decode()

    async def test_nothing_is_skipped_when_everything_fits(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
        ready_store: ObjectStore,
        page_attachments: None,
    ) -> None:
        actor = await full_access(session, user, space)
        await self._page_with_image(session, permissions, actor, space, ready_store)
        members = self._members(
            await PageService(session, permissions, store=ready_store).export_space(actor, space.id)
        )
        assert SKIPPED_MANIFEST not in members

    async def test_a_deleted_attachment_leaves_the_body_alone(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
        ready_store: ObjectStore,
        page_attachments: None,
    ) -> None:
        """읽을 수 없는 첨부의 주소를 바꾸면 무엇이 있었는지도 사라진다."""
        actor = await full_access(session, user, space)
        row = await self._page_with_image(session, permissions, actor, space, ready_store)
        await AttachmentService(session, ready_store).delete(actor, row.id)

        members = self._members(
            await PageService(session, permissions, store=ready_store).export_space(actor, space.id)
        )
        assert f"attachment:{row.id}/a.png" in members["안내.md"].decode()
        assert not any(".assets/" in name for name in members)

    async def test_one_attachment_two_references_is_packed_once(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
        ready_store: ObjectStore,
        page_attachments: None,
    ) -> None:
        """같은 첨부를 두 표기로 가리킬 수 있다. 두 번 담으면 ZIP 에 같은
        이름이 두 개 들어가고 상한도 두 배로 깎인다."""
        actor = await full_access(session, user, space)
        row = await self._page_with_image(session, permissions, actor, space, ready_store)
        pages = PageService(session, permissions, store=ready_store)
        page = (await pages.get_by_path(actor, space.key, "안내")).page
        await pages.update(
            actor,
            page.id,
            body=f"![1](attachment:{row.id}/a.png) [2](attachment:{row.id})",
        )

        archive = await pages.export_space(actor, space.id)
        assert [n for n in self._names(archive) if n.endswith("a.png")] == [
            f"안내.assets/{row.id}/a.png"
        ]
        body = self._members(archive)["안내.md"].decode()
        assert body.count(f"안내.assets/{row.id}/a.png") == 2

    async def test_without_a_store_the_scheme_stays(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
        ready_store: ObjectStore,
        page_attachments: None,
    ) -> None:
        """스토리지가 없으면 손대지 않는다. 링크를 지우는 것보다 낫다."""
        actor = await full_access(session, user, space)
        row = await self._page_with_image(session, permissions, actor, space, ready_store)
        members = self._members(
            await PageService(session, permissions).export_space(actor, space.id)
        )
        assert f"attachment:{row.id}/a.png" in members["안내.md"].decode()


class TestCopyKeepsRestrictions:
    """복사본이 제한을 잃으면 안 된다.

    제한이 걸린 문서를 복사하면 새 문서에는 제한이 없다. 복사한 사람은 원래
    볼 수 있던 사람이니 권한 상승은 아니지만, **누구나 볼 수 있는 사본이
    조용히 생긴다** — 가린 의미가 사라진다.
    """

    async def test_a_restricted_page_stays_restricted_when_copied(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        other: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        service = PageService(session, permissions)
        secret = await service.create(actor, NewPage(space_id=space.id, title="Secret"))
        await service.set_restrictions(
            actor, secret.page.id, mode="view", principals=[("user", user.id)]
        )

        await grant(
            session,
            principal_id=other.id,
            permissions_granted=(perms.PAGE_VIEW,),
            scope=Scope.space(space.id),
        )

        # 최상위로 복사한다 — 물려받을 상위 제한이 없는 자리다.
        copied = await service.copy(actor, secret.page.id, new_parent_id=None)
        with pytest.raises(PermissionDeniedError):
            await service.get(actor_for(other), copied.page.id)

    async def test_the_copy_does_not_mention_someone_who_cannot_open_it(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        other: User,
        space: Space,
    ) -> None:
        """사본을 만든 **뒤에** 제한을 걸었더니, 그 사이에 나간 알림이 못 보는
        사람에게 문서 제목을 보여 줬다."""
        actor = await full_access(session, user, space)
        await grant(
            session,
            principal_id=other.id,
            permissions_granted=(perms.PAGE_VIEW,),
            scope=Scope.space(space.id),
        )
        service = PageService(session, permissions)
        secret = await service.create(
            actor, NewPage(space_id=space.id, title="비밀 계획", publish=True)
        )
        await service.set_restrictions(
            actor, secret.page.id, mode="view", principals=[("user", user.id)]
        )
        await service.update(actor, secret.page.id, body=f"검토자 [@Other](user:{other.id})")

        copied = await service.copy(actor, secret.page.id, new_parent_id=None)
        await session.flush()

        event = (
            await session.execute(
                select(OutboxEvent).where(OutboxEvent.aggregate_id == copied.page.id)
            )
        ).scalar_one()
        assert event.payload["mentioned_ids"] == []

    async def test_children_keep_their_own_restrictions_too(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        other: User,
        space: Space,
    ) -> None:
        """가지째 복사한다. 아래쪽 문서에 따로 걸린 제한도 따라가야 한다."""
        actor = await full_access(session, user, space)
        service = PageService(session, permissions)
        top = await service.create(actor, NewPage(space_id=space.id, title="Handbook"))
        inner = await service.create(
            actor, NewPage(space_id=space.id, title="Salaries", parent_id=top.page.id)
        )
        await service.set_restrictions(
            actor, inner.page.id, mode="view", principals=[("user", user.id)]
        )

        await grant(
            session,
            principal_id=other.id,
            permissions_granted=(perms.PAGE_VIEW,),
            scope=Scope.space(space.id),
        )

        copied = await service.copy(actor, top.page.id, new_parent_id=None)
        tree = await service.tree(actor, space.id)
        child = next(n for n in tree if n.path == f"{copied.page.path}/salaries")
        with pytest.raises(PermissionDeniedError):
            await service.get(actor_for(other), child.id)


class TestSearchIndexMatchesTheRealReadRule:
    """색인의 제한이 실제 열람 판정보다 **느슨하면 내용이 샌다.**

    문서를 여는 판정(`_passes_restrictions`)은 자기 자신과 모든 조상의 제한을
    차례로 통과해야 통과시킨다. 색인에 적는 값이 그보다 너그러우면, 열면
    403 인 문서의 제목과 본문 발췌가 검색 결과에 뜬다.
    """

    async def _indexed_viewers(self, session: AsyncSession, page_id: UUID) -> list[UUID] | None:
        from ieum.modules.search.models import SearchDocument

        row = (
            await session.execute(select(SearchDocument).where(SearchDocument.entity_id == page_id))
        ).scalar_one()
        return row.restricted_to

    async def test_a_nested_restriction_narrows_it(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        other: User,
        space: Space,
    ) -> None:
        """`/A` 는 나만, `/A/B` 는 남만 — 그러면 **아무도** 못 본다.

        가장 가까운 제한 하나만 쓰면 색인에는 "남이 볼 수 있다" 고 적혔다.
        그 사람은 `/A` 에서 막혀 문서를 못 여는데 검색에는 떴다.
        """
        actor = await full_access(session, user, space)
        service = PageService(session, permissions)
        top = await service.create(actor, NewPage(space_id=space.id, title="Locked", publish=True))
        inner = await service.create(
            actor,
            NewPage(space_id=space.id, title="Inside", parent_id=top.page.id, publish=True),
        )
        await service.set_restrictions(
            actor, top.page.id, mode="view", principals=[("user", user.id)]
        )
        await service.set_restrictions(
            actor, inner.page.id, mode="view", principals=[("user", other.id)]
        )

        # 교집합이 비었다. `None`(제한 없음)이 아니라 빈 목록이어야 한다.
        assert await self._indexed_viewers(session, inner.page.id) == []

        await grant(
            session,
            principal_id=other.id,
            permissions_granted=(perms.PAGE_VIEW,),
            scope=Scope.space(space.id),
        )
        # 색인이 말하는 것과 문을 지키는 것이 같은 답을 낸다.
        with pytest.raises(PermissionDeniedError):
            await service.get(actor_for(other), inner.page.id)

    async def test_an_ancestor_restriction_still_applies_on_its_own(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        """자기에게 규칙이 없으면 조상 것을 그대로 물려받는다."""
        actor = await full_access(session, user, space)
        service = PageService(session, permissions)
        top = await service.create(actor, NewPage(space_id=space.id, title="Locked", publish=True))
        inner = await service.create(
            actor,
            NewPage(space_id=space.id, title="Inside", parent_id=top.page.id, publish=True),
        )
        await service.set_restrictions(
            actor, top.page.id, mode="view", principals=[("user", user.id)]
        )

        assert await self._indexed_viewers(session, inner.page.id) == [user.id]

    async def test_an_unrestricted_page_stays_unrestricted(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        """빈 목록과 `None` 을 헷갈리면 모든 문서가 사라진다."""
        actor = await full_access(session, user, space)
        service = PageService(session, permissions)
        page = await service.create(actor, NewPage(space_id=space.id, title="Open", publish=True))
        assert await self._indexed_viewers(session, page.page.id) is None

    async def test_a_full_reindex_keeps_the_same_rule(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        other: User,
        space: Space,
    ) -> None:
        """**재색인이 제한을 되돌려 놓았다.**

        `reindex.py` 가 같은 규칙을 자기 손으로 한 벌 더 쓰고 있었고, 그쪽은
        가장 가까운 제한 하나만 봤다. 서비스를 고쳐도 전체 재색인 한 번이면
        다시 샜다. 이제 두 자리가 같은 함수를 쓴다.
        """
        from ieum.reindex import reindex_all

        actor = await full_access(session, user, space)
        service = PageService(session, permissions)
        top = await service.create(actor, NewPage(space_id=space.id, title="Locked", publish=True))
        inner = await service.create(
            actor,
            NewPage(space_id=space.id, title="Inside", parent_id=top.page.id, publish=True),
        )
        await service.set_restrictions(
            actor, top.page.id, mode="view", principals=[("user", user.id)]
        )
        await service.set_restrictions(
            actor, inner.page.id, mode="view", principals=[("user", other.id)]
        )

        await reindex_all(session)
        assert await self._indexed_viewers(session, inner.page.id) == []
        assert await self._indexed_viewers(session, top.page.id) == [user.id]

    async def test_a_copy_carries_its_restriction_into_the_index(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        """**사본의 제한이 색인에 안 실렸다.**

        `create` 가 색인할 때는 제한이 아직 없었고, 제한은 그 뒤에 복사됐다.
        그래서 사본은 열면 403 인데 검색에는 제목과 본문 발췌가 떴다.
        """
        actor = await full_access(session, user, space)
        service = PageService(session, permissions)
        secret = await service.create(
            actor, NewPage(space_id=space.id, title="Secret", publish=True)
        )
        await service.set_restrictions(
            actor, secret.page.id, mode="view", principals=[("user", user.id)]
        )

        copied = await service.copy(actor, secret.page.id, new_parent_id=None)
        assert await self._indexed_viewers(session, copied.page.id) == [user.id]


class TestPrintablePaper:
    """인쇄물로 내보낼 재료 (B17).

    **조판은 여기서 시험하지 않는다** — `test_paper.py` 가 순수 함수로 본다.
    여기서 보는 것은 권한과 첨부, 즉 조판기에 **무엇이 넘어가는가**다:

    - 볼 수 없는 문서는 장에 안 들어간다. 인쇄물은 파일로 사람 손을 타고
      옮겨 다니므로 특히 위험하다.
    - 첨부 바이트는 여기서 ACL 을 보고 채운다. `core.paper` 는 바이트만 받는다.
    """

    async def test_a_page_becomes_one_chapter(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        pages = PageService(session, permissions)
        view = await pages.create(
            actor, NewPage(space_id=space.id, title="인쇄 문서", body="본문이다.", publish=True)
        )

        paper = await pages.export_paper(actor, view.page.id)
        assert paper.title == "인쇄 문서"
        assert [c.title for c in paper.chapters] == ["인쇄 문서"]
        assert "본문이다." in paper.chapters[0].body

    async def test_the_space_keeps_tree_order(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        """장 순서가 문서 트리 순서다. 흔들리면 같은 스페이스를 두 번
        내보냈을 때 다른 책이 나온다."""
        actor = await full_access(session, user, space)
        pages = PageService(session, permissions)
        parent = await pages.create(actor, NewPage(space_id=space.id, title="가이드", publish=True))
        await pages.create(
            actor,
            NewPage(space_id=space.id, title="하위", parent_id=parent.page.id, publish=True),
        )
        await pages.create(actor, NewPage(space_id=space.id, title="나중", publish=True))

        paper = await pages.export_space_paper(actor, space.id)
        titles = [c.title for c in paper.chapters]
        # 부모가 자식보다 먼저 온다.
        assert titles.index("가이드") < titles.index("하위")
        assert set(titles) >= {"가이드", "하위", "나중"}

    async def test_a_restricted_page_stays_out(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        """**제목만으로도 새는 것이 있다.**

        인쇄물은 파일이 되어 사람 손을 타고 옮겨 다닌다 — 볼 수 없는 문서가
        한 장으로 들어가면 그 뒤로는 우리가 손쓸 수 있는 것이 없다.
        """
        actor = await full_access(session, user, space)
        pages = PageService(session, permissions)
        await pages.create(actor, NewPage(space_id=space.id, title="열린 문서", publish=True))
        secret = await pages.create(
            actor, NewPage(space_id=space.id, title="닫힌 문서", publish=True)
        )
        await pages.set_restrictions(
            actor, secret.page.id, mode="view", principals=[("user", user.id)]
        )

        stranger_user = User(email=f"s-{new_id()}@example.com", display_name="남", status="active")
        session.add(stranger_user)
        await session.flush()
        stranger = await full_access(session, stranger_user, space)

        titles = [c.title for c in (await pages.export_space_paper(stranger, space.id)).chapters]
        assert "열린 문서" in titles
        assert "닫힌 문서" not in titles

    async def test_the_attachment_bytes_come_along(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
        ready_store: ObjectStore,
        page_attachments: None,
    ) -> None:
        """조판기는 **본문에 적힌 주소로** 그림을 찾는다. 그래서 열쇠가
        `attachment:` 를 뗀 그대로여야 한다 — 어긋나면 그림이 조용히 빠진다."""
        actor = await full_access(session, user, space)
        blob = b"\x89PNG\r\n\x1a\n" + b"pixels"
        pages = PageService(session, permissions, store=ready_store)
        view = await pages.create(
            actor, NewPage(space_id=space.id, title="그림 문서", publish=True)
        )
        row = await AttachmentService(session, ready_store).ingest(
            actor,
            owner_type=wiki_attachments.OWNER_PAGE,
            owner_id=view.page.id,
            filename="a.png",
            mime="image/png",
            data=blob,
        )
        await pages.update(actor, view.page.id, body=f"![그림](attachment:{row.id}/a.png)")

        paper = await pages.export_paper(actor, view.page.id)
        assert paper.assets[f"{row.id}/a.png"].data == blob
        assert paper.assets[f"{row.id}/a.png"].media_type == "image/png"


class TestCommentsDoNotStopTheServer:
    """코멘트 목록이 **이벤트 루프를 붙잡으면 안 된다.**

    앵커를 다시 붙이는 일은 `difflib` 이라 긴 문서에서 초 단위로 걸린다. 그걸
    루프에서 그냥 돌리면, 그동안 이 워커가 받아 둔 **다른 모든 요청이 같이
    선다** — 문서 하나에 달린 코멘트 목록이 서버 전체를 멈추는 셈이다.

    그래서 여기서 재는 것은 "빠른가" 가 아니라 **"그동안 다른 일이 돌았는가"**
    다. 빠르기만 보면 나중에 누가 루프에서 돌리도록 되돌려도, 문서가 작은
    테스트에서는 여전히 초록이다.
    """

    async def test_the_loop_keeps_running_while_anchors_are_rebuilt(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        actor = await full_access(session, user, space)
        await grant(
            session,
            principal_id=user.id,
            permissions_granted=(perms.COMMENT_ADD,),
            scope=Scope.space(space.id),
        )
        view = await PageService(session, permissions).create(
            actor, NewPage(space_id=space.id, title="Runbook", body="본문이 있다", publish=True)
        )
        comments = PageCommentService(session, permissions)
        await comments.add(actor, view.page.id, body="여기", anchor={"exact": "본문이"})

        # 진짜로 오래 걸리는 문서를 만드는 대신, 걸리는 일을 **대신 세운다.**
        # 어차피 재는 것은 "그 일이 루프 위에서 도느냐" 하나다.
        slept = asyncio.Event()

        def slow(*args: object, **kwargs: object) -> list[object]:
            time.sleep(0.4)
            return [Relocation(match=None, decided=False)]

        monkeypatch.setattr(service_module, "relocate_all", slow)

        async def heartbeat() -> int:
            beats = 0
            while not slept.is_set():
                await asyncio.sleep(0.01)
                beats += 1
            return beats

        ticker = asyncio.ensure_future(heartbeat())
        try:
            await comments.list_for(actor, view.page.id)
        finally:
            slept.set()
        beats = await ticker

        # 0.4 초 동안 10ms 마다면 수십 번이다. 루프가 잡혀 있었으면 한 자리다.
        assert beats >= 10, f"루프가 {beats}번밖에 못 돌았다 — 앵커 계산이 루프를 잡고 있다"


class TestSlugsAgreeWithTheUniqueIndex:
    """새 slug 을 고르는 규칙이 DB 의 유일 인덱스와 **어긋나면 안 된다.**

    느슨하면 IntegrityError 로 500 이 나고, 그 500 은 사용자에게 아무 말도
    못 한다 — 무엇과 부딪혔는지가 화면에 안 보이는 행이기 때문이다.
    """

    async def test_an_archived_sibling_still_holds_its_slug(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        """보관은 지우는 게 아니다. 행은 남고, 인덱스는 그 행을 센다."""
        actor = await full_access(session, user, space)
        pages = PageService(session, permissions)
        parent = await pages.create(actor, NewPage(space_id=space.id, title="상위", publish=True))
        first = await pages.create(
            actor, NewPage(space_id=space.id, parent_id=parent.page.id, title="보고서")
        )
        await pages.archive(actor, first.page.id)

        again = await pages.create(
            actor, NewPage(space_id=space.id, parent_id=parent.page.id, title="보고서")
        )
        await session.flush()
        assert again.page.slug != first.page.slug
        assert again.page.path != first.page.path

    async def test_an_archived_root_page_still_holds_its_slug(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        pages = PageService(session, permissions)
        first = await pages.create(actor, NewPage(space_id=space.id, title="공지"))
        await pages.archive(actor, first.page.id)

        again = await pages.create(actor, NewPage(space_id=space.id, title="공지"))
        await session.flush()
        assert again.page.slug != first.page.slug

    async def test_moving_onto_an_archived_sibling_does_not_blow_up(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        pages = PageService(session, permissions)
        target = await pages.create(actor, NewPage(space_id=space.id, title="옮길 곳"))
        buried = await pages.create(
            actor, NewPage(space_id=space.id, parent_id=target.page.id, title="문서")
        )
        await pages.archive(actor, buried.page.id)
        wanderer = await pages.create(actor, NewPage(space_id=space.id, title="문서"))

        moved = await pages.move(actor, wanderer.page.id, new_parent_id=target.page.id)
        await session.flush()
        assert moved.page.slug != buried.page.slug


class TestTheBlogAddressIsReserved:
    """블로그 글 주소는 `blog/<slug>` 다. 그 앞자리를 트리 문서가 가져가면 안 된다.

    유일 인덱스는 `kind` 로 나뉘어 있어서 이걸 안 막아 준다 — 최상위 문서
    `blog` 와 블로그 글은 서로 다른 것으로 본다. 그런데 **경로는 같아진다.**
    """

    async def test_a_top_level_page_does_not_take_it(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        pages = PageService(session, permissions)
        view = await pages.create(actor, NewPage(space_id=space.id, title="Blog", publish=True))
        assert view.page.slug != "blog"
        assert view.page.path != "blog"

    async def test_a_child_under_it_cannot_shadow_a_post(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        """이게 진짜 사고다 — 경로가 똑같아지면 경로로 찾는 자리가 500 이 난다."""
        actor = await full_access(session, user, space)
        pages = PageService(session, permissions)
        post = await pages.create(
            actor, NewPage(space_id=space.id, title="릴리스", kind="blog", publish=True)
        )
        parent = await pages.create(actor, NewPage(space_id=space.id, title="Blog", publish=True))
        child = await pages.create(
            actor, NewPage(space_id=space.id, parent_id=parent.page.id, title="릴리스")
        )
        await session.flush()

        assert post.page.path == "blog/릴리스"
        assert child.page.path != post.page.path
        # 경로로 찾을 때 두 행이 나오면 안 된다.
        assert await pages._pages.get_by_path(space.id, "blog/릴리스") is not None

    async def test_moving_a_page_to_the_root_does_not_take_it_either(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        pages = PageService(session, permissions)
        holder = await pages.create(actor, NewPage(space_id=space.id, title="어딘가"))
        inner = await pages.create(
            actor, NewPage(space_id=space.id, parent_id=holder.page.id, title="Blog")
        )
        assert inner.page.slug == "blog"  # 하위에서는 괜찮다

        moved = await pages.move(actor, inner.page.id, new_parent_id=None)
        await session.flush()
        assert moved.page.slug != "blog"


class TestAPostPublishedLaterStillHasADate:
    """블로그 목록은 `published_at` 으로 정렬한다.

    만들 때만 적으면, 초안으로 써 뒀다가 나중에 공개한 글은 영영 NULL 이다.
    포스트그레스는 내림차순에서 NULL 을 **맨 앞**에 놓으므로, 그 글이 블로그
    맨 위에 박혀서 안 내려온다.
    """

    async def test_publishing_a_draft_post_stamps_the_time(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        pages = PageService(session, permissions)
        draft = await pages.create(
            actor, NewPage(space_id=space.id, title="나중에 낼 글", kind="blog", publish=False)
        )
        assert draft.page.published_at is None

        opened = await pages.update(actor, draft.page.id, publish=True)
        await session.flush()
        assert opened.page.published_at is not None

    async def test_it_does_not_jump_to_the_top_of_the_blog(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        actor = await full_access(session, user, space)
        pages = PageService(session, permissions)
        draft = await pages.create(
            actor, NewPage(space_id=space.id, title="먼저 쓴 초안", kind="blog", publish=False)
        )
        await pages.create(
            actor, NewPage(space_id=space.id, title="그냥 낸 글", kind="blog", publish=True)
        )
        await pages.update(actor, draft.page.id, publish=True)
        await session.flush()

        rows, _ = await pages.posts(actor, space.id, limit=10, offset=0)
        # 나중에 공개했으니 맨 앞이 맞다. 하지만 **날짜가 있어서** 맨 앞인
        # 것이지, 날짜가 없어서가 아니어야 한다.
        assert rows[0].page.title == "먼저 쓴 초안"
        assert all(r.page.published_at is not None for r in rows)

    async def test_publishing_twice_does_not_move_the_date(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        user: User,
        space: Space,
    ) -> None:
        """이미 낸 글을 고쳐도 게시 시각은 그대로다 — 목록 순서가 흔들린다."""
        actor = await full_access(session, user, space)
        pages = PageService(session, permissions)
        post = await pages.create(
            actor, NewPage(space_id=space.id, title="낸 글", kind="blog", publish=True)
        )
        first = post.page.published_at
        assert first is not None

        again = await pages.update(actor, post.page.id, body="고쳤다", publish=True)
        await session.flush()
        assert again.page.published_at == first
