"""issues 데이터 접근. 쿼리만 한다."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import CursorResult, Select, delete, func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from ieum.core.pagination import Page, PageRequest, cursor_field
from ieum.core.permissions import Acl
from ieum.modules.issues.models import (
    FieldDefinition,
    Issue,
    IssueCategory,
    IssueComment,
    IssueFieldValue,
    IssueHistory,
    IssueLabel,
    IssueLink,
    IssueType,
    SecurityLevel,
    Version,
    Workflow,
    WorkflowState,
    WorkflowTransition,
)
from ieum.modules.issues.visibility import visible_issues

#: 조상을 거슬러 오르는 상한. 화면이 만드는 트리는 하위 3단까지지만 이관은
#: 소스의 깊이를 그대로 옮기므로 넉넉히 둔다. 이 값은 순환이 섞였을 때
#: 질의가 끝나게 하는 울타리이지 트리 깊이 규칙이 아니다.
MAX_ANCESTOR_DEPTH = 100

#: `issue.key_seq` 가 담는 가장 큰 값 (int4).
MAX_KEY_SEQ = 2**31 - 1

#: 이슈 트리를 줄 세우는 advisory lock 의 첫 키. 둘째 키가 프로젝트다.
#: 위키(`WIKI`)·메일(`MAIL`)의 것과 겹치지 않게 골랐다.
_TREE_LOCK = 0x4953_5355  # "ISSU"


class WorkflowRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def get(self, workflow_id: UUID) -> Workflow | None:
        return await self._s.get(Workflow, workflow_id)

    async def get_by_name(self, name: str) -> Workflow | None:
        stmt = select(Workflow).where(Workflow.name == name)
        return (await self._s.execute(stmt)).scalar_one_or_none()

    def add(self, workflow: Workflow) -> Workflow:
        self._s.add(workflow)
        return workflow

    async def state(self, state_id: UUID) -> WorkflowState | None:
        return await self._s.get(WorkflowState, state_id)

    async def states_by_ids(self, state_ids: Sequence[UUID]) -> dict[UUID, WorkflowState]:
        """여러 상태를 한 번에. 목록 화면이 행마다 조회하지 않게 한다."""
        unique = list(dict.fromkeys(state_ids))
        if not unique:
            return {}
        stmt = select(WorkflowState).where(WorkflowState.id.in_(unique))
        return {row.id: row for row in (await self._s.execute(stmt)).scalars()}

    async def states_of(self, workflow_id: UUID) -> list[WorkflowState]:
        stmt = (
            select(WorkflowState)
            .where(WorkflowState.workflow_id == workflow_id)
            .order_by(WorkflowState.position, WorkflowState.name)
        )
        return list((await self._s.execute(stmt)).scalars().all())

    async def initial_state(self, workflow_id: UUID) -> WorkflowState | None:
        stmt = (
            select(WorkflowState)
            .where(WorkflowState.workflow_id == workflow_id)
            .where(WorkflowState.is_initial.is_(True))
        )
        return (await self._s.execute(stmt)).scalar_one_or_none()

    async def transitions_from(
        self, workflow_id: UUID, from_state_id: UUID
    ) -> list[WorkflowTransition]:
        """해당 상태에서 나갈 수 있는 전이. from_state_id 가 NULL 인 전역 전이 포함."""
        stmt = (
            select(WorkflowTransition)
            .where(WorkflowTransition.workflow_id == workflow_id)
            .where(
                (WorkflowTransition.from_state_id == from_state_id)
                | WorkflowTransition.from_state_id.is_(None)
            )
            .order_by(WorkflowTransition.position, WorkflowTransition.name)
        )
        return list((await self._s.execute(stmt)).scalars().all())

    async def transition(self, transition_id: UUID) -> WorkflowTransition | None:
        return await self._s.get(WorkflowTransition, transition_id)

    async def all_workflows(self) -> list[Workflow]:
        stmt = select(Workflow).order_by(Workflow.name)
        return list((await self._s.execute(stmt)).scalars().all())

    async def state_counts(self) -> dict[UUID, int]:
        rows = (
            await self._s.execute(
                select(WorkflowState.workflow_id, func.count(WorkflowState.id)).group_by(
                    WorkflowState.workflow_id
                )
            )
        ).all()
        return {row[0]: row[1] for row in rows}

    async def transition_counts(self) -> dict[UUID, int]:
        rows = (
            await self._s.execute(
                select(WorkflowTransition.workflow_id, func.count(WorkflowTransition.id)).group_by(
                    WorkflowTransition.workflow_id
                )
            )
        ).all()
        return {row[0]: row[1] for row in rows}

    async def transitions_of(self, workflow_id: UUID) -> list[WorkflowTransition]:
        """전이 전부. 전역 전이(`from_state_id IS NULL`)도 포함한다 —
        관리 화면은 어디서든 갈 수 있는 길을 보여 줘야 한다."""
        stmt = (
            select(WorkflowTransition)
            .where(WorkflowTransition.workflow_id == workflow_id)
            .order_by(WorkflowTransition.position, WorkflowTransition.name)
        )
        return list((await self._s.execute(stmt)).scalars().all())

    async def types_using(self, workflow_id: UUID) -> list[IssueType]:
        """이 워크플로우를 쓰는 이슈 유형. 고칠 때 영향 범위다."""
        stmt = (
            select(IssueType)
            .where(IssueType.workflow_id == workflow_id)
            .order_by(IssueType.position, IssueType.name)
        )
        return list((await self._s.execute(stmt)).scalars().all())


class IssueTypeRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def get(self, type_id: UUID) -> IssueType | None:
        return await self._s.get(IssueType, type_id)

    def add(self, issue_type: IssueType) -> IssueType:
        self._s.add(issue_type)
        return issue_type

    async def available_for(self, project_id: UUID) -> list[IssueType]:
        """전역 유형 + 이 프로젝트 전용 유형."""
        stmt = (
            select(IssueType)
            .where(IssueType.project_id.is_(None) | (IssueType.project_id == project_id))
            .order_by(IssueType.position, IssueType.name)
        )
        return list((await self._s.execute(stmt)).scalars().all())

    async def default_for(self, project_id: UUID) -> IssueType | None:
        types = await self.available_for(project_id)
        return next((t for t in types if not t.is_subtask), None)


class VersionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def list_for(self, project_id: UUID) -> list[Version]:
        """프로젝트의 버전 전부.

        릴리스된 버전도 빼지 않는다 — 이미 그 버전을 가리키는 이슈가 있고,
        목록에서 사라지면 편집 화면이 값을 이름 없는 UUID 로 보여주게 된다.
        정렬은 미출시 먼저, 그다음 릴리스 예정일 순.
        """
        stmt = (
            select(Version)
            .where(Version.project_id == project_id)
            .order_by(
                Version.status == "released",
                Version.release_date.nulls_last(),
                Version.name,
            )
        )
        return list((await self._s.execute(stmt)).scalars().all())


class FieldDefinitionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def get_by_key(self, key: str) -> FieldDefinition | None:
        stmt = select(FieldDefinition).where(FieldDefinition.key == key)
        return (await self._s.execute(stmt)).scalar_one_or_none()

    def add(self, definition: FieldDefinition) -> FieldDefinition:
        self._s.add(definition)
        return definition

    async def get(self, definition_id: UUID) -> FieldDefinition | None:
        return await self._s.get(FieldDefinition, definition_id)

    async def all_definitions(self) -> list[FieldDefinition]:
        """정의 전부. 관리 화면이 쓴다 — 프로젝트·유형 제한과 무관하게 본다."""
        stmt = select(FieldDefinition).order_by(FieldDefinition.position, FieldDefinition.name)
        return list((await self._s.execute(stmt)).scalars().all())

    async def value_counts(self) -> dict[str, int]:
        """필드 키별로 값을 들고 있는 이슈 수.

        지우기 전에 알아야 한다. `issue_field_value.field_key` 에는 FK 가
        없어서(정의가 없는 키도 담길 수 있다) 지우기가 값을 자동으로
        치우지 않는다.
        """
        rows = (
            await self._s.execute(
                select(IssueFieldValue.field_key, func.count()).group_by(IssueFieldValue.field_key)
            )
        ).all()
        return {row[0]: row[1] for row in rows}

    async def delete_definition(self, definition_id: UUID, key: str) -> int:
        """정의와 그 값을 함께 지운다. 지운 값의 개수를 돌려준다.

        **값을 남기면 되살아난다.** FK 가 없으므로 정의만 지우면 값은 보이지
        않는 채로 남고, 나중에 같은 키로 정의를 다시 만들면 그 값이 다시
        나타난다 — 종류가 달라졌으면 위젯이 엉뚱한 것을 그린다. 그룹을 지울
        때 역할 할당을 함께 지우는 것과 같은 판단이다.
        """
        result: CursorResult[Any] = await self._s.execute(  # type: ignore[assignment]
            delete(IssueFieldValue).where(IssueFieldValue.field_key == key)
        )
        await self._s.execute(delete(FieldDefinition).where(FieldDefinition.id == definition_id))
        return int(result.rowcount or 0)

    async def applicable_to(
        self, *, project_id: UUID, issue_type_id: UUID
    ) -> list[FieldDefinition]:
        """이 프로젝트·유형에 보이는 필드 정의.

        NULL 은 '제한 없음'이다. 전역 필드는 어디서나 보이고, 프로젝트가
        지정된 필드는 그 프로젝트에서만 보인다.
        """
        stmt = (
            select(FieldDefinition)
            .where(
                FieldDefinition.project_id.is_(None) | (FieldDefinition.project_id == project_id)
            )
            .where(
                FieldDefinition.issue_type_id.is_(None)
                | (FieldDefinition.issue_type_id == issue_type_id)
            )
            .order_by(FieldDefinition.position, FieldDefinition.name)
        )
        return list((await self._s.execute(stmt)).scalars().all())


class IssueRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def get(self, issue_id: UUID) -> Issue | None:
        return await self._s.get(Issue, issue_id)

    async def lock_tree(self, project_id: UUID) -> None:
        """이 프로젝트의 부모-자식과 진행률을 바꾸는 일을 **한 번에 하나씩** 한다.

        순환 검사와 롤업은 고치는 이슈 하나가 아니라 조상 사슬과 형제 전부를
        믿는다. 행만 잠그면 A→B 와 B→A 가 서로를 못 본 채 둘 다 통과한다.

        **행 잠금보다 먼저 잡는다.** 부르는 쪽이 모두 이 순서를 지키고, 여러
        이슈를 함께 쓰는 경로도 이것부터 잡으므로 서로를 기다리는 고리가 안
        생긴다. 트랜잭션이 끝나면 풀린다.
        """
        await self._s.execute(
            select(func.pg_advisory_xact_lock(_TREE_LOCK, func.hashtext(str(project_id))))
        )

    async def lock(self, issue_id: UUID) -> Issue | None:
        """이슈를 잠그고 **지금 값으로 다시 읽는다.**

        잠금을 기다리는 동안 남이 고친 것이 읽은 값에 안 보이면, 버전을 견줘도
        옛 버전끼리 맞아떨어진다. 아직 안 민 변경이 덮이지 않게 먼저 민다.

        `FOR NO KEY UPDATE` 다 — 이 이슈를 가리키는 코멘트·작업 로그가 달리는
        것까지 막을 이유는 없다.
        """
        await self._s.flush()
        stmt = (
            select(Issue)
            .where(Issue.id == issue_id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
        return (await self._s.execute(stmt)).scalar_one_or_none()

    async def lock_many(self, issue_ids: Sequence[UUID]) -> None:
        """여러 이슈를 한 트랜잭션에서 고치기 전에. 언제나 **같은 순서로** 잡는다.

        고른 순서대로 하나씩 잡으면, 겹치는 이슈를 다른 순서로 고른 두 일괄
        편집이 서로를 기다리다 한쪽이 500 으로 죽는다.
        """
        projects = (
            await self._s.execute(
                select(Issue.project_id).where(Issue.id.in_(issue_ids)).distinct()
            )
        ).scalars()
        for project_id in sorted(projects):
            await self.lock_tree(project_id)
        await self._s.execute(
            select(Issue.id)
            .where(Issue.id.in_(issue_ids))
            .order_by(Issue.id)
            .with_for_update(key_share=True)
        )

    async def get_by_key_seq(self, project_id: UUID, key_seq: int) -> Issue | None:
        if key_seq > MAX_KEY_SEQ:
            # 있을 수 없는 번호다. 그대로 보내면 드라이버가 거절하고 500 이 된다.
            return None
        stmt = select(Issue).where(Issue.project_id == project_id).where(Issue.key_seq == key_seq)
        return (await self._s.execute(stmt)).scalar_one_or_none()

    def add(self, issue: Issue) -> Issue:
        self._s.add(issue)
        return issue

    async def get_many(self, issue_ids: Sequence[UUID]) -> list[Issue]:
        if not issue_ids:
            return []
        stmt = select(Issue).where(Issue.id.in_(issue_ids))
        return list((await self._s.execute(stmt)).scalars().all())

    async def children_of(self, parent_id: UUID) -> list[Issue]:
        stmt = select(Issue).where(Issue.parent_id == parent_id).where(Issue.archived_at.is_(None))
        return list((await self._s.execute(stmt)).scalars().all())

    async def ancestor_ids(self, issue_id: UUID) -> list[UUID]:
        """자신을 포함한 조상, 가까운 것부터. 부모-자식 순환을 막는 데 쓴다.

        **순환이 이미 있어도 끝난다.** 순환을 막으려고 부르는 질의가 순환을
        만나면 멈추지 않는 것은 앞뒤가 바뀐 일이다 — 화면은 막지만 이관이나
        DB 직접 수정으로 생길 수 있고, 그때 `UNION ALL` 재귀는 같은 둘을 영원히
        번갈아 내며 요청 하나가 커넥션을 붙잡는다. 그래서 깊이를 세어
        `MAX_ANCESTOR_DEPTH` 에서 끊고, 돌아온 줄은 한 번만 남긴다.
        """
        base = (
            select(Issue.id, Issue.parent_id, literal(1).label("depth"))
            .where(Issue.id == issue_id)
            .cte("issue_ancestors", recursive=True)
        )
        parent = Issue.__table__.alias("p")
        base = base.union_all(
            select(parent.c.id, parent.c.parent_id, (base.c.depth + 1).label("depth"))
            .join(base, base.c.parent_id == parent.c.id)
            .where(base.c.depth < MAX_ANCESTOR_DEPTH)
        )
        rows = (await self._s.execute(select(base.c.id).order_by(base.c.depth))).scalars().all()
        return list(dict.fromkeys(rows))

    async def category_in(self, project_id: UUID, category_id: UUID) -> bool:
        stmt = select(IssueCategory.id).where(
            IssueCategory.id == category_id, IssueCategory.project_id == project_id
        )
        return (await self._s.execute(stmt)).first() is not None

    async def subtree_height(self, issue_id: UUID) -> int:
        """자신을 1 로 세어 아래로 몇 단인가. 휴지통의 것은 세지 않는다."""
        tree = (
            select(Issue.id, literal(1).label("depth"))
            .where(Issue.id == issue_id)
            .cte("issue_subtree", recursive=True)
        )
        child = Issue.__table__.alias("c")
        tree = tree.union_all(
            select(child.c.id, (tree.c.depth + 1).label("depth"))
            .join(tree, child.c.parent_id == tree.c.id)
            .where(child.c.archived_at.is_(None), tree.c.depth < MAX_ANCESTOR_DEPTH)
        )
        return int((await self._s.execute(select(func.max(tree.c.depth)))).scalar_one() or 1)

    async def list_page(
        self,
        request: PageRequest,
        *,
        acl: Acl,
        project_id: UUID | None = None,
        include_archived: bool = False,
    ) -> Page[Issue]:
        """목록은 권한 검사가 아니라 필터링이다 (auth.md 5절).

        스코프만으로는 부족하다. 보안 레벨이 걸린 이슈는 단건 조회에서
        관문(`SecurityLevelGuard`)에 막히는데, 목록은 그 관문을 지나지
        않는다 — 같은 조건을 SQL 로 한 번 더 건다(`visibility.py`).
        """
        if acl.is_empty:
            return Page(items=[])

        stmt: Select[tuple[Issue]] = select(Issue).where(visible_issues(acl.principal_ids))
        if not acl.is_global:
            stmt = stmt.where(Issue.project_id.in_(acl.project_ids))
        if project_id is not None:
            stmt = stmt.where(Issue.project_id == project_id)
        if not include_archived:
            stmt = stmt.where(Issue.archived_at.is_(None))

        payload = request.cursor_payload
        if payload:
            stmt = stmt.where(Issue.id > cursor_field(payload, "id", UUID))
        # UUIDv7 은 시간 정렬이 되므로 id 하나로 안정적인 커서가 된다.
        stmt = stmt.order_by(Issue.id).limit(request.fetch_limit)

        rows = list((await self._s.execute(stmt)).scalars().all())
        return Page.from_rows(rows, request, lambda i: {"id": str(i.id)})

    async def count_in_project(self, project_id: UUID) -> int:
        stmt = (
            select(func.count())
            .select_from(Issue)
            .where(Issue.project_id == project_id)
            .where(Issue.archived_at.is_(None))
        )
        return int((await self._s.execute(stmt)).scalar_one())


class IssueFieldValueRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def for_issue(self, issue_id: UUID) -> dict[str, Any]:
        stmt = select(IssueFieldValue).where(IssueFieldValue.issue_id == issue_id)
        rows = (await self._s.execute(stmt)).scalars().all()
        return {row.field_key: row.value for row in rows}

    async def set(self, issue_id: UUID, field_key: str, value: Any) -> None:
        existing = await self._s.get(IssueFieldValue, (issue_id, field_key))
        if value is None:
            if existing is not None:
                await self._s.delete(existing)
            return
        if existing is None:
            self._s.add(IssueFieldValue(issue_id=issue_id, field_key=field_key, value=value))
        else:
            existing.value = value


class IssueLabelRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def for_issue(self, issue_id: UUID) -> list[str]:
        stmt = (
            select(IssueLabel.label)
            .where(IssueLabel.issue_id == issue_id)
            .order_by(IssueLabel.label)
        )
        return list((await self._s.execute(stmt)).scalars().all())

    async def replace(self, issue_id: UUID, labels: list[str]) -> None:
        await self._s.execute(delete(IssueLabel).where(IssueLabel.issue_id == issue_id))
        for label in sorted(set(labels)):
            self._s.add(IssueLabel(issue_id=issue_id, label=label))


class IssueLinkRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    def add(self, link: IssueLink) -> IssueLink:
        self._s.add(link)
        return link

    async def exists(self, from_id: UUID, to_id: UUID, kind: str) -> bool:
        stmt = (
            select(func.count())
            .select_from(IssueLink)
            .where(IssueLink.from_issue_id == from_id)
            .where(IssueLink.to_issue_id == to_id)
            .where(IssueLink.kind == kind)
        )
        return bool((await self._s.execute(stmt)).scalar_one())

    async def get(self, link_id: UUID) -> IssueLink | None:
        return await self._s.get(IssueLink, link_id)

    async def for_issue(self, issue_id: UUID) -> list[IssueLink]:
        stmt = select(IssueLink).where(
            (IssueLink.from_issue_id == issue_id) | (IssueLink.to_issue_id == issue_id)
        )
        return list((await self._s.execute(stmt)).scalars().all())


class CommentRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def get(self, comment_id: UUID) -> IssueComment | None:
        return await self._s.get(IssueComment, comment_id)

    def add(self, comment: IssueComment) -> IssueComment:
        self._s.add(comment)
        return comment

    async def list_for_issue(self, issue_id: UUID, *, include_internal: bool) -> list[IssueComment]:
        """내부 노트는 권한이 있을 때만 SQL 단계에서 포함한다.

        가져온 뒤 걸러내면 실수 한 번에 고객에게 노출된다.
        """
        stmt = (
            select(IssueComment)
            .where(IssueComment.issue_id == issue_id)
            .where(IssueComment.archived_at.is_(None))
        )
        if not include_internal:
            stmt = stmt.where(IssueComment.is_internal.is_(False))
        stmt = stmt.order_by(IssueComment.created_at)
        return list((await self._s.execute(stmt)).scalars().all())


class HistoryRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    def record(
        self, *, issue_id: UUID, actor_id: UUID | None, changes: list[dict[str, Any]]
    ) -> IssueHistory | None:
        """변경이 없으면 기록하지 않는다. 빈 이력이 쌓이면 타임라인이 못 쓰게 된다."""
        if not changes:
            return None
        entry = IssueHistory(issue_id=issue_id, actor_id=actor_id, changes=changes)
        self._s.add(entry)
        return entry

    async def for_issue(self, issue_id: UUID) -> list[IssueHistory]:
        stmt = (
            select(IssueHistory)
            .where(IssueHistory.issue_id == issue_id)
            .order_by(IssueHistory.created_at)
        )
        return list((await self._s.execute(stmt)).scalars().all())


class SecurityLevelRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def get(self, level_id: UUID) -> SecurityLevel | None:
        return await self._s.get(SecurityLevel, level_id)

    def add(self, level: SecurityLevel) -> SecurityLevel:
        self._s.add(level)
        return level


__all__ = [
    "CommentRepository",
    "FieldDefinitionRepository",
    "HistoryRepository",
    "IssueFieldValueRepository",
    "IssueLabelRepository",
    "IssueLinkRepository",
    "IssueRepository",
    "IssueTypeRepository",
    "SecurityLevelRepository",
    "WorkflowRepository",
]
