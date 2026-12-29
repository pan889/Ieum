"""issues 의 공개 인터페이스.

`desk` 는 이슈 위에 얹히고(티켓 = 이슈), `wiki` 는 entity_link 로 참조한다.
둘 다 이 파일만 import 한다.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ieum.core.context import Actor
from ieum.core.pagination import Page, PageRequest
from ieum.core.permissions import PermissionService, Scope, get_permission_service
from ieum.modules.issues import permissions as perms
from ieum.modules.issues.models import STATE_CATEGORIES as _STATE_CATEGORIES
from ieum.modules.issues.models import Issue
from ieum.modules.issues.repository import IssueRepository, WorkflowRepository
from ieum.modules.issues.visibility import visible_issues
from ieum.modules.org import contracts as org

if TYPE_CHECKING:
    from ieum.modules.issues.service import IssueView


@dataclass(frozen=True, slots=True)
class IssueRef:
    """다른 모듈이 이슈를 참조할 때 쓰는 최소 정보."""

    id: UUID
    project_id: UUID
    key_seq: int
    summary: str
    state_id: UUID
    state_category: str
    assignee_id: UUID | None
    #: 1~5. `desk` 의 자동화 조건이 본다 (C9).
    priority: int
    is_archived: bool


async def get_issue(session: AsyncSession, issue_id: UUID) -> IssueRef | None:
    issue = await IssueRepository(session).get(issue_id)
    if issue is None:
        return None
    state = await WorkflowRepository(session).state(issue.state_id)
    return IssueRef(
        id=issue.id,
        project_id=issue.project_id,
        key_seq=issue.key_seq,
        summary=issue.summary,
        state_id=issue.state_id,
        state_category=state.category if state else "",
        assignee_id=issue.assignee_id,
        priority=issue.priority,
        is_archived=issue.is_archived,
    )


async def can_view_issue(
    session: AsyncSession,
    permissions: PermissionService,
    actor: Actor,
    issue_id: UUID,
) -> bool:
    """이 사람이 이 이슈를 볼 수 있나. **보안 레벨까지 본다.**

    바깥 모듈이 "이 이슈를 이 사람에게 보여도 되나" 를 물을 때 쓴다. 권한
    이름과 스코프와 객체 수준 제한을 어떻게 엮는지는 이 모듈이 안다 —
    부르는 쪽이 `issue.view` 라는 문자열과 프로젝트 스코프를 스스로 조립하면
    규칙이 바뀔 때 그쪽만 옛것이 된다.
    """
    issue = await IssueRepository(session).get(issue_id)
    if issue is None:
        return False
    return await permissions.has(
        session,
        actor,
        perms.ISSUE_VIEW,
        scope=Scope.project(issue.project_id),
        subject=issue,
    )


async def is_resolved(session: AsyncSession, issue_id: UUID) -> bool:
    """완료 여부. 상태 '이름'이 아니라 category 로 판단한다.

    사용자가 상태 이름을 뭐라고 짓든 시스템은 category 를 본다 —
    SLA 클럭 정지·번다운 계산이 여기에 걸린다.
    """
    ref = await get_issue(session, issue_id)
    return ref is not None and ref.state_category == "done"


def issue_model() -> type[Issue]:
    """core 의 권한 가드 등록에 쓸 타입. 인스턴스를 노출하지 않는다."""
    return Issue


async def get_issue_by_key(session: AsyncSession, key: str) -> IssueRef | None:
    """`ENG-12` 로 찾는다. 본문의 `issue:ENG-12` 링크를 푸는 데 쓴다.

    키는 사람이 손으로 쓴 글자다. 모양이 틀리면 조용히 None 이다 — 문서
    저장을 막을 일이 아니다.
    """
    project_key, _, number = key.rpartition("-")
    if not project_key or not (number.isascii() and number.isdigit()):
        return None
    project = await org.get_project_by_key(session, project_key.upper())
    if project is None:
        return None
    issue = await IssueRepository(session).get_by_key_seq(project.id, int(number))
    return await get_issue(session, issue.id) if issue else None


# ── 데스크(티켓) 계약 ───────────────────────────────────────────
#
# 티켓은 이슈다 (ADR-0003). `desk` 는 이슈 모델을 볼 수 없으므로, 티켓을
# 만들고 목록에 그리는 데 필요한 것만 여기서 내준다.


@dataclass(frozen=True, slots=True)
class TicketIssue:
    """포털 목록·상세 한 줄. 표시에 필요한 것만 담는다."""

    id: UUID
    project_id: UUID
    key: str
    summary: str
    description: str | None
    #: 상태 이름은 관리자가 지은 데이터다(번역하지 않는다). category 는
    #: 시스템 값이므로 화면이 그것으로 색·문구를 고른다.
    state_name: str
    state_category: str
    priority: int
    created_at: datetime
    updated_at: datetime
    custom_fields: dict[str, Any]


@dataclass(frozen=True, slots=True)
class FieldDefinitionRef:
    """폼이 위젯을 고르는 데 필요한 정의. `description` 은 내주지 않는다 —
    한국어로 고정된 개발자용 메모다 (i18n.md 1절)."""

    key: str
    name: str
    kind: str
    config: dict[str, Any]
    is_required: bool
    position: int


async def get_issue_type(
    session: AsyncSession, *, project_id: UUID, issue_type_id: UUID
) -> str | None:
    """이 프로젝트에서 쓸 수 있는 유형이면 이름을, 아니면 None 을 돌려준다.

    "있는가" 가 아니라 "이 프로젝트에서 쓸 수 있는가" 를 본다. 다른 프로젝트
    전용 유형을 요청 유형에 걸어 두면 폼은 저장되고 제출은 실패한다.
    """
    from ieum.modules.issues.repository import IssueTypeRepository

    types = await IssueTypeRepository(session).available_for(project_id)
    return next((t.name for t in types if t.id == issue_type_id), None)


@dataclass(frozen=True, slots=True)
class IssueTypeRef:
    """이 프로젝트에서 쓸 수 있는 이슈 유형 하나.

    `workflow_id` 를 함께 내는 이유: 유형을 고르면 **상태의 후보가 정해진다**.
    이관이 "이 종류로 올 것은 이 상태들 중 하나여야 한다" 를 판단하려면
    둘을 같이 봐야 한다.
    """

    id: UUID
    name: str
    #: 하위 작업 전용 유형인가. 이관이 부모 없는 이슈를 여기로 넣으면
    #: 만들어지는 순간 규칙에 걸린다.
    is_subtask: bool
    workflow_id: UUID


async def get_project_issue_types(session: AsyncSession, project_id: UUID) -> list[IssueTypeRef]:
    """이 프로젝트에서 쓸 수 있는 이슈 유형 전부.

    `get_project_states` 와 짝이다. 이관이 소스의 종류 이름을 여기에 견준다.
    """
    from ieum.modules.issues.repository import IssueTypeRepository

    return [
        IssueTypeRef(
            id=row.id, name=row.name, is_subtask=row.is_subtask, workflow_id=row.workflow_id
        )
        for row in await IssueTypeRepository(session).available_for(project_id)
    ]


async def get_field_definitions(
    session: AsyncSession, *, project_id: UUID, issue_type_id: UUID
) -> list[FieldDefinitionRef]:
    """이 프로젝트·유형에 뜨는 커스텀 필드 정의. 요청 유형 폼이 쓴다."""
    from ieum.modules.issues.repository import FieldDefinitionRepository

    rows = await FieldDefinitionRepository(session).applicable_to(
        project_id=project_id, issue_type_id=issue_type_id
    )
    return [
        FieldDefinitionRef(
            key=row.key,
            name=row.name,
            kind=row.kind,
            config=dict(row.config),
            is_required=row.is_required,
            position=row.position,
        )
        for row in rows
    ]


async def create_ticket(
    session: AsyncSession,
    permissions: PermissionService,
    actor: Actor,
    *,
    project_id: UUID,
    issue_type_id: UUID,
    summary: str,
    description: str | None,
    custom_fields: dict[str, Any],
    anonymous: bool = False,
    require_fields: bool = True,
) -> TicketIssue:
    """**권한 검사 없이** 이슈를 만든다. 포털 제출 전용이다.

    `desk` 가 "이 포털이 이 요청 유형을 열어 두었는가" 를 이미 판단했다는
    전제다. 그래서 이름에 `ticket` 이 들어간다 — 범용 생성 통로가 아니다.

    `anonymous` 면 신고자를 남기지 않는다(게스트 요청). 주소는 `desk` 의
    `ticket_ext.guest_email` 이 갖는다 — 검증되지 않은 값이므로 이슈의
    신고자 자리에 올려 놓지 않는다.

    `require_fields=False` 는 필수 커스텀 필드가 비어도 만든다. 폼이 없는
    통로(메일)가 쓴다 — 보낸 사람에게는 그 칸을 채울 방법이 없다.
    """
    from ieum.modules.issues.service import IssueService, NewIssue

    service = IssueService(session, permissions)
    view = await service.create_authorized(
        actor,
        NewIssue(
            project_id=project_id,
            type_id=issue_type_id,
            summary=summary,
            description=description,
            custom_fields=custom_fields,
        ),
        anonymous=anonymous,
        require_fields=require_fields,
    )
    return _ticket(view)


def _ticket(view: IssueView) -> TicketIssue:
    return TicketIssue(
        id=view.issue.id,
        project_id=view.issue.project_id,
        key=view.key,
        summary=view.issue.summary,
        description=view.issue.description,
        state_name=view.state_name,
        state_category=view.state_category,
        priority=view.issue.priority,
        created_at=view.issue.created_at,
        updated_at=view.issue.updated_at,
        custom_fields=dict(view.custom_fields),
    )


async def get_tickets(session: AsyncSession, issue_ids: Sequence[UUID]) -> dict[UUID, TicketIssue]:
    """여러 티켓을 한 번에. 포털 목록이 행마다 조회하지 않게 한다.

    **권한을 보지 않는다.** 목록의 범위는 `ticket_ext` 쪽에서 이미 좁혀졌고
    (자기 것 또는 자기 조직 것), 여기서 다시 이슈 권한을 보면 고객은 아무
    것도 못 본다.
    """
    if not issue_ids:
        return {}
    from ieum.modules.issues.service import IssueService

    # 권한 서비스가 필요 없는 경로다. 조회 전용 서비스를 만드는 대신
    # 리포지토리로 바로 간다 — `to_view` 가 권한을 보지 않기 때문이다.
    repo = IssueRepository(session)
    issues = await repo.get_many(list(dict.fromkeys(issue_ids)))
    if not issues:
        return {}
    service = IssueService(session, get_permission_service())
    return {issue.id: _ticket(await service.to_view(issue)) for issue in issues}


# ── 고객이 보는 대화 ───────────────────────────────────────────
#
# 내부 노트는 **고객에게 절대 나가지 않는다** (auth.md 5절). 그 보장을
# 구조로 만든다: 아래 두 함수에는 `include_internal` 매개변수가 **없다.**
# 매개변수로 두면 어딘가에서 True 가 흘러 들어오고, 그 한 번이 사고다.


@dataclass(frozen=True, slots=True)
class PublicComment:
    """고객이 볼 수 있는 코멘트 하나. `is_internal` 이 없다 — 언제나 False 다."""

    id: UUID
    author_id: UUID | None
    body: str
    created_at: datetime
    edited_at: datetime | None


async def get_public_comment(session: AsyncSession, comment_id: UUID) -> PublicComment | None:
    """코멘트 하나. **내부 노트면 `None` 이다.**

    이벤트 페이로드에 본문을 싣지 않고 이 함수로 읽는 이유가 둘 있다:

    1. 아웃박스에 내부 노트 본문이 복사되지 않는다. 페이로드는 로그·재처리·
       디버깅에서 통째로 찍히는 값이고, 그 자리에 고객에게 보이면 안 되는 글이
       있으면 안 된다.
    2. **거절이 구조가 된다.** 부르는 쪽(desk 의 메일 발송)이 `is_internal`
       플래그를 잘못 읽어도 여기서 못 가져간다 — 자물쇠가 둘이 된다.
    """
    from ieum.modules.issues.models import IssueComment

    row = await session.get(IssueComment, comment_id)
    if row is None or row.is_internal or row.archived_at is not None:
        return None
    return PublicComment(
        id=row.id,
        author_id=row.author_id,
        body=row.body,
        created_at=row.created_at,
        edited_at=row.edited_at,
    )


async def list_public_comments(session: AsyncSession, issue_id: UUID) -> list[PublicComment]:
    """공개 코멘트만. **내부 노트는 SQL 단계에서 빠진다.**

    권한을 보지 않는다 — 이 티켓이 이 고객의 것인지는 `desk` 가 이미
    판단했고, 고객에게는 `issue.view` 가 없으므로 여기서 다시 보면 아무
    것도 못 본다.
    """
    from ieum.modules.issues.repository import CommentRepository

    rows = await CommentRepository(session).list_for_issue(issue_id, include_internal=False)
    return [
        PublicComment(
            id=row.id,
            author_id=row.author_id,
            body=row.body,
            created_at=row.created_at,
            edited_at=row.edited_at,
        )
        for row in rows
    ]


async def add_public_comment(
    session: AsyncSession, actor: Actor, issue_id: UUID, body: str, *, anonymous: bool = False
) -> PublicComment:
    """고객의 회신. **언제나 공개**이고 권한을 보지 않는다.

    `anonymous` 면 작성자를 남기지 않는다 — 메일로 온 회신(C6)이 그렇다.
    게스트 액터의 `user_id` 는 nil UUID 이고, 그것을 작성자로 넣으면 FK 가
    거절한다. `create_ticket` 과 같은 판단이다.

    `CommentService.add` 를 쓰지 않는 이유는 그쪽이 `issue.comment.add` 를
    요구하기 때문이다 — 고객에게 그 권한을 주면 포털 밖의 이슈에도 코멘트를
    달 수 있게 된다.

    알림은 나간다: 상담원이 회신을 못 보면 티켓이 멈춘다.
    """
    from ieum.core.markdown import normalize as normalize_markdown
    from ieum.core.outbox import publish
    from ieum.modules.issues import events as issue_events
    from ieum.modules.issues.models import IssueComment
    from ieum.modules.issues.repository import CommentRepository

    text = normalize_markdown(body)
    if not text:
        from ieum.core.exceptions import ValidationError

        raise ValidationError("내용을 비울 수 없다.", code="issues.comment_empty")

    issue = await IssueRepository(session).get(issue_id)
    if issue is None:
        from ieum.core.exceptions import NotFoundError

        raise NotFoundError("요청을 찾을 수 없다.")

    comment = CommentRepository(session).add(
        IssueComment(
            issue_id=issue_id,
            author_id=None if anonymous else actor.user_id,
            body=text,
            is_internal=False,
        )
    )
    await session.flush()

    project = await org.get_project(session, issue.project_id)
    publish(
        session,
        issue_events.IssueCommented(
            aggregate_id=issue.id,
            project_id=issue.project_id,
            issue_key=f"{project.key}-{issue.key_seq}" if project else "",
            summary=issue.summary,
            comment_id=comment.id,
            actor_id=actor.user_id,
            is_internal=False,
            assignee_id=issue.assignee_id,
            reporter_id=issue.reporter_id,
            # 고객의 회신에서 멘션을 풀지 않는다. 고객은 내부 사람의 이름을
            # 몰라야 하고, 본문에 `@` 를 적었다고 내부 사용자를 찾아 주면
            # 그 자체가 이름을 확인해 주는 통로가 된다.
            mentioned_ids=[],
        ),
    )
    return PublicComment(
        id=comment.id,
        author_id=comment.author_id,
        body=comment.body,
        created_at=comment.created_at,
        edited_at=comment.edited_at,
    )


# ── 큐 (C3) ────────────────────────────────────────────────────
#
# 큐는 IQL 로 만든 티켓 목록이다. 질의를 실행하는 것은 `issues` 의 일이고
# (컴파일러·ACL·이슈 모델이 여기 있다), "티켓만" 이라는 조건은 `desk` 가
# 자기 테이블로 만들어 넘긴다.


@dataclass(frozen=True, slots=True)
class TicketRow:
    """큐 한 줄. 상세(`TicketIssue`)보다 가볍다.

    **행마다 조회하지 않는다.** 처음에는 `TicketIssue` 를 그대로 냈는데, 그건
    `to_view` 를 행마다 부르므로 라벨·커스텀 필드까지 한 줄에 다섯 번씩
    조회한다 — 50줄이면 백 번이 넘고, 큐는 상담원이 하루 종일 여는 화면이다.
    목록에 필요한 것만 담고 `to_summaries`(배치 조회)를 쓴다. 그 헬퍼는
    이슈 목록·검색이 이미 쓰고 있었다.
    """

    id: UUID
    project_id: UUID
    key: str
    summary: str
    state_name: str
    state_category: str
    priority: int
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class IqlProblem:
    """질의가 틀렸을 때. 코드와 사람이 읽을 문구, 그리고 위치."""

    code: str
    message: str
    details: dict[str, Any]


async def validate_iql(
    session: AsyncSession, permissions: PermissionService, actor: Actor, iql: str
) -> IqlProblem | None:
    """문법·필드 검증. 실행하지 않는다. 맞으면 `None` 이다.

    **큐를 저장할 때 부른다.** 저장은 되고 실행이 실패하는 큐를 만들 수 없게
    하는 것이 요점이다 — 요청 유형 폼에서 같은 판단을 했다. 큐가 그런 상태로
    남으면 사이드바에 이름은 있는데 눌렀을 때만 실패하고, 그 사이 그 큐로
    들어와야 할 티켓들은 아무도 안 본다.
    """
    from ieum.modules.issues.search import SearchService

    result = await SearchService(session, permissions).validate(actor, iql)
    if result.valid:
        return None
    error = result.error or {}
    return IqlProblem(
        # 기본값은 실제 IQL 코드 접두사와 같아야 한다. 한 번 `issues.` 로
        # 적었고, 그러면 카탈로그에 없는 코드가 화면에 그대로 찍힌다.
        code=str(error.get("code", "iql.invalid")),
        message=str(error.get("message", "질의를 읽을 수 없다.")),
        details={k: v for k, v in error.items() if k not in ("code", "message")},
    )


async def run_iql(
    session: AsyncSession,
    permissions: PermissionService,
    actor: Actor,
    iql: str,
    request: PageRequest,
    *,
    extra_where: ColumnElement[bool] | None = None,
) -> Page[TicketRow]:
    """IQL 을 **실행자 권한으로** 돌린다.

    큐를 만든 사람의 권한을 승계하지 않는다. 승계하면 큐를 공유하는 것이 곧
    권한 상승이 된다(query-language.md 6절, 저장 필터와 같은 판단이다).

    `extra_where` 는 부르는 쪽의 조건을 한 질의에 넣는 자리다 — 밖에서
    걸러내면 페이지가 어긋난다.
    """
    from ieum.modules.issues.search import SearchService
    from ieum.modules.issues.service import IssueService

    page = await SearchService(session, permissions).search(
        actor, iql, request, extra_where=extra_where
    )
    service = IssueService(session, permissions)
    return Page(
        items=[
            TicketRow(
                id=row.issue.id,
                project_id=row.issue.project_id,
                key=row.key,
                summary=row.issue.summary,
                state_name=row.state_name,
                state_category=row.state_category,
                priority=row.issue.priority,
                created_at=row.issue.created_at,
                updated_at=row.issue.updated_at,
            )
            for row in await service.to_summaries(page.items)
        ],
        next_cursor=page.next_cursor,
        total=page.total,
    )


@dataclass(frozen=True, slots=True)
class WindowAgentFact:
    """창 안 이슈를 담당자별로 센 한 줄.

    다른 모듈(데스크 리포트)이 이슈 컬럼을 못 보므로, **세는 것까지 이쪽에서
    한다.** 행을 통째로 내주면 상한이 필요해지고, 상한이 걸린 평균은 어떤
    부분집합의 평균인지 말할 수 없다.
    """

    assignee_id: UUID | None
    #: 창 안에 만들어진 것.
    total: int
    #: 그중 끝난 것(`resolved_at` 이 있는 것).
    resolved: int
    #: 끝난 것들의 **벽시계** 평균(초). 하나도 없으면 `None`.
    #:
    #: 업무 시간이 아니다 — SLA 와 같은 축으로 읽으면 안 된다. 0 이 아니라
    #: `None` 인 이유: 0 은 "즉시 해결" 로 읽힌다.
    average_wallclock_seconds: int | None


def window_issue_ids(
    *,
    project_id: UUID,
    starts_at: datetime,
    ends_at: datetime,
    principal_ids: frozenset[UUID],
    extra_where: Any = None,
) -> Any:
    """창 안에 **만들어진** 이슈 id 의 서브질의.

    `principal_ids` 는 보는 사람이다. 못 보는 이슈는 숫자에도 안 넣는다 —
    합이 하나 다르면 숨긴 이슈가 있다는 사실이 샌다.

    다른 모듈이 자기 테이블(`sla_clock` 등)을 이 창으로 좁힐 때 쓴다. 컬럼을
    여럿 내주는 대신 서브질의 하나를 내주는 이유: 컬럼 다섯 개를 넘기면 사실상
    모델을 넘긴 것이고, 그러면 경계가 이름만 남는다.
    """
    stmt = select(Issue.id).where(
        Issue.project_id == project_id,
        Issue.created_at >= starts_at,
        Issue.created_at <= ends_at,
        Issue.archived_at.is_(None),
        visible_issues(principal_ids),
    )
    if extra_where is not None:
        stmt = stmt.where(extra_where)
    return stmt


async def window_agent_facts(
    session: AsyncSession,
    *,
    project_id: UUID,
    starts_at: datetime,
    ends_at: datetime,
    principal_ids: frozenset[UUID],
    extra_where: Any = None,
) -> list[WindowAgentFact]:
    """창 안 이슈를 담당자별로 센다. **담당자 없음도 한 줄이다.**

    `window_issue_ids` 와 **같은 이슈를** 세야 한다 — 두 값이 한 화면에 선다.

    `extra_where` 는 부르는 쪽의 조건이다 — 데스크가 "티켓인 이슈만" 을
    여기로 넘긴다(큐가 `run_iql` 에 넘기는 것과 같은 방식).
    """
    elapsed = func.extract("epoch", Issue.resolved_at - Issue.created_at)
    stmt = (
        select(
            Issue.assignee_id,
            func.count(Issue.id).label("total"),
            func.count(Issue.resolved_at).label("resolved"),
            func.avg(elapsed).label("wallclock"),
        )
        .where(
            Issue.project_id == project_id,
            Issue.created_at >= starts_at,
            Issue.created_at <= ends_at,
            Issue.archived_at.is_(None),
            visible_issues(principal_ids),
        )
        .group_by(Issue.assignee_id)
        .order_by(func.count(Issue.id).desc(), Issue.assignee_id)
    )
    if extra_where is not None:
        stmt = stmt.where(extra_where)
    return [
        WindowAgentFact(
            assignee_id=row.assignee_id,
            total=int(row.total),
            resolved=int(row.resolved),
            average_wallclock_seconds=None if row.wallclock is None else int(row.wallclock),
        )
        for row in (await session.execute(stmt)).all()
    ]


def issue_id_column() -> Any:
    """`issue.id` 컬럼. 다른 모듈이 자기 테이블과 이 이슈를 잇는 조건을
    만들 때 쓴다 — 모델 자체를 내주지 않으려고 컬럼 하나만 낸다."""
    return Issue.id


#: 상태 분류의 어휘. **이슈가 소유한다** — 다른 모듈이 상태를 분류로
#: 다룰 때(desk 의 SLA·자동화) 문자열을 손으로 적지 않도록 여기서 낸다.
STATE_CATEGORIES: tuple[str, ...] = _STATE_CATEGORIES


@dataclass(frozen=True, slots=True)
class StateRef:
    """워크플로우 상태 하나. 다른 모듈이 상태를 **고르게** 할 때 쓴다.

    `workflow_name` 을 함께 내는 이유: 같은 이름의 상태가 워크플로우마다
    따로 있다("대기" 가 버그 워크플로우에도, 문의 워크플로우에도 있다).
    이름만 보여 주면 목록에 똑같은 줄이 둘 뜨고 어느 쪽을 고른 건지 알 수
    없다.
    """

    id: UUID
    name: str
    category: str
    workflow_name: str
    #: 어느 워크플로우의 상태인가. 유형을 고르면 상태의 후보가 정해지므로
    #: (`IssueTypeRef.workflow_id`), 고른 짝이 맞는지 보려면 둘을 견줘야 한다.
    workflow_id: UUID


async def get_project_states(session: AsyncSession, project_id: UUID) -> list[StateRef]:
    """이 프로젝트의 이슈가 있을 수 있는 상태 전부.

    프로젝트에서 쓸 수 있는 이슈 유형 → 그 유형들의 워크플로우 → 상태.
    `desk` 의 SLA 정책이 "이 상태에서는 시계를 멈춘다" 를 고르는 데 쓴다.
    """
    from ieum.modules.issues.models import Workflow, WorkflowState
    from ieum.modules.issues.repository import IssueTypeRepository

    types = await IssueTypeRepository(session).available_for(project_id)
    workflow_ids = {t.workflow_id for t in types}
    if not workflow_ids:
        return []
    rows = (
        await session.execute(
            select(WorkflowState, Workflow.name)
            .join(Workflow, Workflow.id == WorkflowState.workflow_id)
            .where(WorkflowState.workflow_id.in_(workflow_ids))
            .order_by(Workflow.name, WorkflowState.position, WorkflowState.name)
        )
    ).all()
    return [
        StateRef(
            id=state.id,
            name=state.name,
            category=state.category,
            workflow_name=workflow_name,
            workflow_id=state.workflow_id,
        )
        for state, workflow_name in rows
    ]


async def raise_priority(session: AsyncSession, issue_id: UUID, *, to: int) -> int | None:
    """우선순위를 올린다. 올렸으면 새 값을, 안 올렸으면 `None`.

    **1 이 가장 높고 5 가 가장 낮다.** 올린다는 것은 숫자를 줄이는 것이다.

    **내리지 않는다.** SLA 에스컬레이션(desk C5)이 부르는데, 이미 사람이 더
    높게 올려 둔 티켓을 규칙이 끌어내리면 그 사람의 판단이 조용히 뒤집힌다.
    규칙은 "적어도 이만큼" 을 뜻한다.

    이력을 **남긴다**(`actor_id` 는 비운다 — 사람이 한 일이 아니다). 안 남기면
    담당자는 자기가 안 만진 값이 바뀐 것을 보고 이유를 찾을 수 없다.
    """
    from ieum.modules.issues.repository import HistoryRepository

    issue = await IssueRepository(session).lock(issue_id)
    if issue is None or issue.priority <= to:
        return None
    HistoryRepository(session).record(
        issue_id=issue_id,
        actor_id=None,
        changes=[{"field": "priority", "from": str(issue.priority), "to": str(to)}],
    )
    issue.priority = to
    await session.flush()
    return to


async def assign_issue(session: AsyncSession, issue_id: UUID, *, to: UUID) -> bool:
    """담당자를 정한다. 바뀌었으면 True.

    **이미 담당자가 있으면 안 바꾼다.** 자동화 규칙(desk C9)이 부르는데,
    사람이 이미 집어 든 티켓을 규칙이 남에게 넘기면 두 사람이 같은 일을
    하거나 아무도 안 한다. 규칙은 "아직 아무도 안 잡았으면 이 사람" 을
    뜻한다 — `raise_priority` 가 "적어도 이만큼" 인 것과 같은 결이다.

    이력을 남긴다(`actor_id` 는 비운다 — 사람이 한 일이 아니다).
    """
    from ieum.modules.issues.repository import HistoryRepository

    issue = await IssueRepository(session).lock(issue_id)
    if issue is None or issue.assignee_id is not None:
        return False
    HistoryRepository(session).record(
        issue_id=issue_id,
        actor_id=None,
        # 사람의 배정(`IssueService.update`)과 같은 모양이어야 이력 질의가 찾는다.
        changes=[{"field": "assignee_id", "from": None, "to": str(to)}],
    )
    issue.assignee_id = to
    await session.flush()
    return True


async def add_comment_as_system(
    session: AsyncSession, issue_id: UUID, body: str, *, is_internal: bool
) -> UUID | None:
    """자동화가 남기는 글. 작성자가 없다.

    `add_public_comment` 와 나누는 이유는 **내부 노트를 쓸 수 있어야** 하기
    때문이다. 그쪽은 이름 그대로 언제나 공개다 — 한 함수에 스위치를 달면
    "공개다" 라는 보증이 사라진다.

    이벤트의 페이로드에 `automated` 를 실어 보낸다. 자동화가 만든 변화가
    자동화를 다시 부르면 고리가 된다 (desk `rules.py`).
    """
    from ieum.core.markdown import normalize as normalize_markdown
    from ieum.core.outbox import publish
    from ieum.modules.issues import events as issue_events
    from ieum.modules.issues.models import IssueComment
    from ieum.modules.issues.repository import CommentRepository

    text = normalize_markdown(body)
    if not text:
        return None
    issue = await IssueRepository(session).get(issue_id)
    if issue is None:
        return None

    comment = CommentRepository(session).add(
        IssueComment(issue_id=issue_id, author_id=None, body=text, is_internal=is_internal)
    )
    await session.flush()
    project = await org.get_project(session, issue.project_id)
    publish(
        session,
        issue_events.IssueCommented(
            aggregate_id=issue_id,
            project_id=issue.project_id,
            issue_key=f"{project.key}-{issue.key_seq}" if project else "",
            summary=issue.summary,
            comment_id=comment.id,
            # 우리 사용자 중 누구도 아니다. 게스트 액터와 같은 자리다.
            actor_id=UUID(int=0),
            is_internal=is_internal,
            assignee_id=issue.assignee_id,
            reporter_id=issue.reporter_id,
            automated=True,
        ),
    )
    return comment.id


# ── 이관이 쓰는 자리 ──────────────────────────────────────────────
#
# **여기 있는 셋은 워크플로를 지나지 않는다.** 그것이 이 자리가 따로 있는
# 이유다.
#
# 평소의 생성은 유형의 시작 상태에서 출발해 전이로만 움직인다. 이관은 그럴
# 수 없다 — 소스의 `Closed` 는 우리가 지금 수행하는 전이가 아니라 **이미
# 일어난 사실**이다. 시작 상태로 넣고 전이를 흉내 내면 이력에 오늘 날짜로
# 가짜 전이가 줄줄이 쌓이고, 그건 옮겨 온 것보다 나쁘다.
#
# 같은 이유로 만든 시각·작성자도 소스의 것을 그대로 쓴다. 안 그러면 3년치
# 이슈가 전부 오늘 만들어진 것이 되고, **그 이력이 이관의 목적이다.**
#
# 그래서 이 문은 좁다: `imports` 모듈만 쓰고, 권한은 그쪽이 이미 봤다
# (`imports.run`, step-up).


@dataclass(frozen=True, slots=True)
class ImportedIssueDraft:
    """이관이 만들 이슈 하나. 상태와 시각을 **직접** 정한다."""

    project_id: UUID
    type_id: UUID
    state_id: UUID
    summary: str
    description: str = ""
    reporter_id: UUID | None = None
    assignee_id: UUID | None = None
    priority: int = 3
    created_at: datetime | None = None
    updated_at: datetime | None = None
    start_date: Any = None
    due_date: Any = None
    #: 소스에서 끝난 시각. 완료 상태로 들어올 때만 채운다.
    resolved_at: datetime | None = None
    progress: int = 0
    labels: tuple[str, ...] = ()


async def create_imported_issue(session: AsyncSession, draft: ImportedIssueDraft) -> UUID:
    """이관이 이슈를 만든다. 만든 것의 id 를 돌려준다."""
    from ieum.modules.issues.models import Issue as IssueModel
    from ieum.modules.issues.repository import IssueLabelRepository

    issue = IssueModel(
        project_id=draft.project_id,
        key_seq=await org.next_issue_number(session, draft.project_id),
        type_id=draft.type_id,
        state_id=draft.state_id,
        summary=draft.summary,
        description=draft.description or None,
        reporter_id=draft.reporter_id,
        assignee_id=draft.assignee_id,
        priority=draft.priority,
        start_date=draft.start_date,
        due_date=draft.due_date,
        resolved_at=draft.resolved_at,
        progress=draft.progress,
    )
    # 시각은 서버 기본값(`now()`)을 **덮어쓴다.** 값을 넣으면 INSERT 에 실려
    # 기본값이 안 쓰인다.
    if draft.created_at is not None:
        issue.created_at = draft.created_at
    if draft.updated_at is not None:
        issue.updated_at = draft.updated_at
    session.add(issue)
    await session.flush()
    labels = sorted(set(draft.labels))
    if labels:
        await IssueLabelRepository(session).replace(issue.id, labels)
    # **검색 색인에 넣는다.** 워크플로는 건너뛰어도 색인은 건너뛰면 안 된다 —
    # 옮겨 온 3년치 이슈가 목록에는 있는데 검색창에서는 한 건도 안 나온다.
    # 평소의 생성과 같은 함수를 같은 트랜잭션에서 부른다(`IssueService._reindex`).
    from ieum.modules.issues.service import index_issue

    project = await org.get_project(session, draft.project_id)
    await index_issue(session, issue, project_key=project.key if project else "", labels=labels)
    return issue.id


async def lock_issue_tree(session: AsyncSession, project_id: UUID) -> None:
    """이관이 적재를 시작할 때 잡는다. 부모를 잇는 동안 화면에서 부모를 바꾸면
    순환 검사가 서로를 못 본다. 이슈를 만들기 **전에** 불러야 한다
    (`IssueRepository.lock_tree`)."""
    await IssueRepository(session).lock_tree(project_id)


async def add_imported_comment(
    session: AsyncSession,
    *,
    issue_id: UUID,
    body: str,
    author_id: UUID | None,
    created_at: datetime | None,
) -> UUID:
    """이관이 코멘트를 붙인다. 이벤트를 내지 않는다 — 3년 전 코멘트로 오늘
    알림이 가면 옮긴 날 모두의 알림함이 터진다."""
    from ieum.modules.issues.models import IssueComment as CommentModel

    comment = CommentModel(issue_id=issue_id, author_id=author_id, body=body)
    if created_at is not None:
        comment.created_at = created_at
        comment.updated_at = created_at
    session.add(comment)
    await session.flush()
    return comment.id


async def has_parent(session: AsyncSession, issue_id: UUID) -> bool:
    issue = await IssueRepository(session).get(issue_id)
    return issue is not None and issue.parent_id is not None


async def set_imported_parent(session: AsyncSession, *, issue_id: UUID, parent_id: UUID) -> bool:
    """부모를 잇는다. 이관이 이슈를 다 만든 **뒤에** 부른다 — 부모가 자식보다
    늦게 올 수 있고, 그때 앞에서 이으려 하면 없는 것을 가리킨다.

    **순환이면 잇지 않고 거짓을 돌려준다.** 묶음 안의 순환은 읽는 자리
    (`read_archive`)가 이미 막지만, 옮긴 뒤 사람이 바꿔 둔 트리와 이번 묶음이
    합쳐져 도는 것은 DB 를 봐야 안다. 거기서 적재를 통째로 거절하면 트리를
    한 번 고친 프로젝트는 다시는 이어서 옮길 수 없다 — 부르는 쪽이 못 이었다고
    적는다.
    """
    from ieum.modules.issues.models import Issue as IssueModel

    issue = await session.get(IssueModel, issue_id)
    if issue is None:
        return False
    if parent_id == issue_id or issue_id in await IssueRepository(session).ancestor_ids(parent_id):
        return False
    issue.parent_id = parent_id
    # 다음 부모 검사가 이 줄을 봐야 한다. autoflush 가 꺼져 있어 밀지 않으면
    # 조상 질의는 방금 이은 것을 모르고, 같은 묶음 안의 순환을 놓친다.
    await session.flush()
    return True


async def link_imported_issues(
    session: AsyncSession, *, from_issue_id: UUID, to_issue_id: UUID, kind: str
) -> bool:
    """관계를 잇는다. 이미 있으면 아무것도 안 하고 거짓을 돌려준다.

    같은 관계를 두 번 넣으면 유니크에 걸려 **트랜잭션 전체가 죽는다** — 이관
    한가운데서 그러면 절반만 들어온 상태가 남는다.
    """
    from sqlalchemy import select as _select

    from ieum.modules.issues.models import IssueLink

    if from_issue_id == to_issue_id:
        return False
    exists = await session.execute(
        _select(IssueLink.id).where(
            IssueLink.from_issue_id == from_issue_id,
            IssueLink.to_issue_id == to_issue_id,
            IssueLink.kind == kind,
        )
    )
    if exists.scalar_one_or_none() is not None:
        return False
    session.add(IssueLink(from_issue_id=from_issue_id, to_issue_id=to_issue_id, kind=kind))
    # **바로 민다.** autoflush 가 꺼져 있어, 안 밀면 위의 확인은 같은 묶음 안에서
    # 방금 넣은 것을 못 본다 — 한 이슈에 같은 관계가 두 줄 적힌 묶음이 그 확인을
    # 그대로 지나 끝의 flush 에서 유니크에 걸리고, 적재가 500 으로 죽는다.
    await session.flush()
    return True


def link_kinds() -> frozenset[str]:
    """우리가 아는 관계 종류. 이관이 소스의 어휘를 여기에 맞춘다."""
    from ieum.modules.issues.models import LINK_KINDS

    return frozenset(LINK_KINDS)
