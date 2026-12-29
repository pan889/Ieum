"""SLA 클럭이 실제로 움직이는지 (feature-map C4·C5).

`calendar.py`·`sla.py` 는 순수 함수라 손으로 계산해 시험했다. 여기는 **행을
쓰는 층**이다: 클럭이 걸리고, 멈추고, 끝나고, 위반이 잡히는지 실제 DB 로 본다.

붙잡는 것:

- `started_at` 은 **티켓이 만들어진 시각**이다. 지금으로 두면 아웃박스가 늦게
  훑은 만큼 모든 티켓이 공짜 시간을 얻는다.
- **내부 노트는 첫 응답이 아니다.** 고객이 볼 수 없는 글로 SLA 를 지킬 수
  있게 두면 그 지표는 아무 것도 뜻하지 않는다.
- **고객 자신의 회신도 응답이 아니다.** 고객이 한 번 더 물어서 우리 SLA 가
  지켜지는 것은 거꾸로다.
- **같은 이벤트를 두 번 받아도 목표가 다시 계산되지 않는다.**
- **멈춰 있는 클럭은 위반으로 잡히지 않는다.** 고객 답변을 기다리는 티켓이
  저절로 위반되면 그건 아무도 잘못하지 않은 위반이다.
- **에스컬레이션은 한 번만 실행된다.** 스윕은 15초마다 돈다 — 표시를 안 남기면
  담당자는 15초마다 호출된다.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ieum.core.events import EventEnvelope
from ieum.core.ids import new_id
from ieum.core.outbox import OutboxEvent
from ieum.core.permissions import PermissionService, set_permission_service
from ieum.core.time import utcnow
from ieum.modules.desk import clock as desk_clock
from ieum.modules.desk.models import BusinessCalendarRow, SlaClock, SlaPolicy, TicketExt
from ieum.modules.identity.models import User
from ieum.modules.issues.models import Issue, IssueType, Workflow, WorkflowState
from ieum.modules.org.models import Project
from ieum.modules.org.repository import OrgPermissionResolver

HOUR = 3600

#: 항상 열려 있는 달력. 클럭의 **배선**을 보는 시험이므로 업무 시간 계산을
#: 끼워 넣지 않는다 — 그건 `test_desk_calendar.py` 가 이미 26개로 본다.
#:
#: **`24:00` 이다.** `23:59` 로 적으면 자정마다 1분이 비어, 목표가 자정을 넘는
#: 시각에 돌린 시험만 60초 어긋난다 — 저녁마다 CI 가 붉어졌다.
ALWAYS_OPEN = {str(day): [["00:00", "24:00"]] for day in range(7)}


@pytest.fixture
def permissions() -> PermissionService:
    service = PermissionService(resolver=OrgPermissionResolver(), step_up_window_seconds=300)
    set_permission_service(service)
    return service


async def _calendar(
    session: AsyncSession, hours: dict[str, object] | None = None
) -> BusinessCalendarRow:
    row = BusinessCalendarRow(
        name=f"cal-{new_id()}",
        timezone="Asia/Seoul",
        working_hours=hours if hours is not None else ALWAYS_OPEN,
        holidays=[],
    )
    session.add(row)
    await session.flush()
    return row


async def _ticket(
    session: AsyncSession, *, created_at: datetime | None = None, priority: int = 3
) -> tuple[Project, Issue, User]:
    """프로젝트·이슈·티켓 확장 한 벌. 포털을 거치지 않는다 — 이 시험이 보는
    것은 클럭이고, 포털 흐름은 다른 파일이 본다."""
    project = Project(key=f"S{new_id().hex[-6:].upper()}", name="SLA")
    session.add(project)
    workflow = Workflow(name=f"wf-{new_id()}")
    session.add(workflow)
    await session.flush()
    open_state = WorkflowState(
        workflow_id=workflow.id, name="Open", category="todo", position=0, is_initial=True
    )
    session.add(open_state)
    issue_type = IssueType(project_id=project.id, name="Request", workflow_id=workflow.id)
    session.add(issue_type)
    customer = User(
        email=f"c-{new_id()}@example.com", display_name="고객", status="active", is_customer=True
    )
    session.add(customer)
    await session.flush()

    issue = Issue(
        project_id=project.id,
        type_id=issue_type.id,
        state_id=open_state.id,
        key_seq=1,
        summary="프린터가 안 됩니다",
        priority=priority,
    )
    session.add(issue)
    await session.flush()
    if created_at is not None:
        issue.created_at = created_at
        await session.flush()
    session.add(TicketExt(issue_id=issue.id, reporter_customer_id=customer.id, channel="portal"))
    await session.flush()
    return project, issue, customer


async def _policy(
    session: AsyncSession,
    project: Project,
    *,
    metric: str = "first_response",
    seconds: int = 4 * HOUR,
    calendar: BusinessCalendarRow | None = None,
    pause_state_ids: list[object] | None = None,
    escalations: list[dict[str, object]] | None = None,
) -> SlaPolicy:
    row = SlaPolicy(
        project_id=project.id,
        name=f"policy-{new_id()}",
        metric=metric,
        calendar_id=(calendar or await _calendar(session)).id,
        goals=[{"seconds": seconds}],
        pause_state_ids=pause_state_ids or [],
        escalations=escalations or [],
    )
    session.add(row)
    await session.flush()
    return row


async def _clock(session: AsyncSession, issue: Issue, policy: SlaPolicy) -> SlaClock | None:
    return await session.get(SlaClock, (issue.id, policy.id))


class TestStartingTheClock:
    async def test_it_starts_from_when_the_ticket_was_made(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        """**지금이 아니라 티켓이 만들어진 시각이다.**

        지금으로 두면 아웃박스가 5분 밀린 날에는 모든 티켓이 5분씩 유리해진다.
        """
        made = datetime(2026, 9, 7, 1, 0, tzinfo=UTC)
        project, issue, _ = await _ticket(session, created_at=made)
        policy = await _policy(session, project, seconds=2 * HOUR)

        assert await desk_clock.start_clocks(session, issue.id) == 1
        row = await _clock(session, issue, policy)
        assert row is not None
        assert row.started_at.astimezone(UTC) == made
        # 항상 열린 달력이라 목표는 정확히 2시간 뒤다.
        assert row.target_at.astimezone(UTC) == made + timedelta(hours=2)

    async def test_a_second_event_does_not_recompute_the_target(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        """아웃박스가 같은 이벤트를 두 번 줄 수 있다. 목표가 다시 계산되면
        재시도한 날의 티켓만 목표가 달라진다."""
        project, issue, _ = await _ticket(session)
        policy = await _policy(session, project)
        await desk_clock.start_clocks(session, issue.id)
        first = await _clock(session, issue, policy)
        assert first is not None
        target = first.target_at

        assert await desk_clock.start_clocks(session, issue.id) == 0
        again = await _clock(session, issue, policy)
        assert again is not None
        assert again.target_at == target

    async def test_a_disabled_policy_does_not_get_a_clock(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        project, issue, _ = await _ticket(session)
        policy = await _policy(session, project)
        policy.is_enabled = False
        await session.flush()
        assert await desk_clock.start_clocks(session, issue.id) == 0

    async def test_a_plain_issue_gets_no_clock(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        """티켓이 아닌 이슈에는 SLA 가 없다 — 고객에게 한 약속이 아니다."""
        project, issue, _ = await _ticket(session)
        await _policy(session, project)
        await session.delete(await session.get(TicketExt, issue.id))
        await session.flush()
        assert await desk_clock.start_clocks(session, issue.id) == 0

    async def test_a_broken_calendar_does_not_kill_the_worker(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        """**달력 하나가 망가졌다고 다른 프로젝트의 클럭까지 멈추면 피해가
        번진다.** 저장할 때 검증하므로 여기 오는 것은 손으로 고친 행이다."""
        project, issue, _ = await _ticket(session)
        broken = await _calendar(session, hours={"0": "월요일 아침부터"})
        await _policy(session, project, calendar=broken)
        # 예외가 아니라 0 이다.
        assert await desk_clock.start_clocks(session, issue.id) == 0


class TestFinishingTheFirstResponse:
    async def test_a_public_reply_from_an_agent_completes_it(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        project, issue, _ = await _ticket(session)
        policy = await _policy(session, project, metric="first_response")
        await desk_clock.start_clocks(session, issue.id)

        agent = await _person(session)
        assert (
            await desk_clock.on_comment(session, issue.id, actor_id=agent.id, is_internal=False)
            == 1
        )
        row = await _clock(session, issue, policy)
        assert row is not None and row.completed_at is not None

    async def test_an_internal_note_does_not(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        """**고객이 볼 수 없는 글로 SLA 를 지킬 수 있게 두면 그 지표는 아무
        것도 뜻하지 않는다.**"""
        project, issue, _ = await _ticket(session)
        policy = await _policy(session, project, metric="first_response")
        await desk_clock.start_clocks(session, issue.id)

        agent = await _person(session)
        assert (
            await desk_clock.on_comment(session, issue.id, actor_id=agent.id, is_internal=True) == 0
        )
        row = await _clock(session, issue, policy)
        assert row is not None and row.completed_at is None

    async def test_the_customers_own_reply_does_not(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        """고객이 한 번 더 물어서 우리 SLA 가 지켜지는 것은 거꾸로다."""
        project, issue, customer = await _ticket(session)
        policy = await _policy(session, project, metric="first_response")
        await desk_clock.start_clocks(session, issue.id)

        assert (
            await desk_clock.on_comment(session, issue.id, actor_id=customer.id, is_internal=False)
            == 0
        )
        row = await _clock(session, issue, policy)
        assert row is not None and row.completed_at is None

    async def test_the_customers_mail_reply_does_not(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        """**메일 티켓에는 요청자 계정이 없다.**

        `reporter_customer_id` 는 비어 있고, 메일로 온 회신의 행위자는 nil
        UUID 다(게스트 액터). 요청자 id 만 비교하던 때는 고객이 메일로 한 번
        더 묻자 첫 응답 SLA 가 끝났다 — 상담원은 아직 아무 말도 안 했는데.
        """
        project, issue, _ = await _ticket(session)
        ticket = await session.get(TicketExt, issue.id)
        assert ticket is not None
        ticket.reporter_customer_id = None
        ticket.guest_email = "hong@school.example"
        ticket.channel = "email"
        await session.flush()
        policy = await _policy(session, project, metric="first_response")
        await desk_clock.start_clocks(session, issue.id)

        assert (
            await desk_clock.on_comment(session, issue.id, actor_id=UUID(int=0), is_internal=False)
            == 0
        )
        row = await _clock(session, issue, policy)
        assert row is not None and row.completed_at is None

    async def test_an_automated_reply_does_not(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        """규칙이 "접수했습니다" 를 공개로 달자마자 첫 응답이 끝나면, 사람이
        아무도 안 본 티켓이 SLA 를 지킨다. **워커가 넘기는 모양 그대로** 본다 —
        이벤트의 `automated` 가 판정까지 닿아야 한다."""
        project, issue, _ = await _ticket(session)
        policy = await _policy(session, project, metric="first_response")
        await desk_clock.start_clocks(session, issue.id)

        envelope = EventEnvelope(
            id=new_id(),
            event_type="issue.commented",
            aggregate_type="issue",
            aggregate_id=issue.id,
            payload={"actor_id": str(UUID(int=0)), "is_internal": False, "automated": True},
        )
        assert await desk_clock.handle_desk_event(desk_clock.ClockContext(session), envelope) == 0
        row = await _clock(session, issue, policy)
        assert row is not None and row.completed_at is None

    async def test_a_colleague_of_the_customer_does_not(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        """같은 조직의 다른 고객이 포털에서 답해도 고객 쪽이다. 요청자 본인만
        빼면 동료가 "저도 그래요" 를 남기는 순간 SLA 가 끝난다."""
        project, issue, _ = await _ticket(session)
        policy = await _policy(session, project, metric="first_response")
        await desk_clock.start_clocks(session, issue.id)
        colleague = User(
            email=f"c-{new_id()}@example.com",
            display_name="동료",
            status="active",
            is_customer=True,
        )
        session.add(colleague)
        await session.flush()

        assert (
            await desk_clock.on_comment(session, issue.id, actor_id=colleague.id, is_internal=False)
            == 0
        )
        row = await _clock(session, issue, policy)
        assert row is not None and row.completed_at is None

    async def test_a_second_reply_does_not_move_the_first_response(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        """갱신되면 그 지표는 "마지막 응답" 이 된다."""
        project, issue, _ = await _ticket(session)
        policy = await _policy(session, project, metric="first_response")
        await desk_clock.start_clocks(session, issue.id)
        agent = await _person(session)
        await desk_clock.on_comment(session, issue.id, actor_id=agent.id, is_internal=False)
        row = await _clock(session, issue, policy)
        assert row is not None
        first = row.completed_at

        assert (
            await desk_clock.on_comment(session, issue.id, actor_id=agent.id, is_internal=False)
            == 0
        )
        assert row.completed_at == first

    async def test_a_reply_does_not_complete_the_resolution_clock(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        """회신은 해결이 아니다. 두 지표를 한 이벤트로 끝내면 해결 SLA 가
        의미를 잃는다."""
        project, issue, _ = await _ticket(session)
        policy = await _policy(session, project, metric="resolution")
        await desk_clock.start_clocks(session, issue.id)
        agent = await _person(session)
        assert (
            await desk_clock.on_comment(session, issue.id, actor_id=agent.id, is_internal=False)
            == 0
        )
        row = await _clock(session, issue, policy)
        assert row is not None and row.completed_at is None


class TestFinishingTheResolution:
    async def test_moving_to_done_completes_it(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        project, issue, _ = await _ticket(session)
        policy = await _policy(session, project, metric="resolution")
        await desk_clock.start_clocks(session, issue.id)
        assert await desk_clock.on_transition(session, issue.id, to_state_category="done") >= 1
        row = await _clock(session, issue, policy)
        assert row is not None and row.completed_at is not None

    async def test_moving_within_open_states_does_not(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        project, issue, _ = await _ticket(session)
        policy = await _policy(session, project, metric="resolution")
        await desk_clock.start_clocks(session, issue.id)
        await desk_clock.on_transition(session, issue.id, to_state_category="in_progress")
        row = await _clock(session, issue, policy)
        assert row is not None and row.completed_at is None


class TestTheSweepsLockWhatTheyTake:
    """**워커가 둘이면 같은 클럭을 둘이 집었다.**

    HA 가이드는 워커를 여러 개 띄워도 된다고 적어 두었다. 그런데 위반·
    에스컬레이션 스윕만 행을 안 잠가서, 두 스윕이 같은 클럭을 같이 읽고 둘 다
    `breached_at` 을 적고 둘 다 돌려줬다 — 위반 알림이 두 통 가고
    에스컬레이션이 두 번 돈다. 아웃박스는 처음부터 잠그고 있었다
    (`fetch_unpublished`).

    **여기서 보는 것은 질의의 모양이다.** 진짜 경쟁을 재현하려면 커밋된 두
    트랜잭션이 필요한데 이 시험 세션은 하나로 굴러간다. 그래도 `FOR UPDATE`
    를 지우면 이 시험이 붉어진다 — 막으려는 것이 바로 그 삭제다.
    """

    def _sql(self, statement: Any) -> str:
        """**Postgres 방언으로 찍어야 한다.** `SKIP LOCKED` 는 방언이 붙여 주는
        것이라, 기본 방언으로 찍으면 `FOR UPDATE` 까지만 나온다."""
        from sqlalchemy.dialects import postgresql

        return str(statement.compile(dialect=postgresql.dialect())).upper()

    async def test_the_breach_sweep_asks_for_a_row_lock(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        captured: list[object] = []
        real = session.execute

        async def spy(statement: object, *args: object, **kwargs: object) -> object:
            captured.append(statement)
            return await real(statement, *args, **kwargs)  # type: ignore[arg-type]

        session.execute = spy  # type: ignore[method-assign]
        try:
            await desk_clock.sweep_breaches(session)
        finally:
            session.execute = real  # type: ignore[method-assign]

        sql = self._sql(captured[0])
        assert "FOR UPDATE" in sql
        assert "SKIP LOCKED" in sql

    async def test_the_escalation_sweep_asks_for_a_row_lock(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        # 잠그는 것은 **돌릴 규칙이 있는** 클럭이다. 하나를 만들어 둔다.
        who = await _person(session)
        project, issue, _ = await _ticket(session)
        policy = await _policy(
            session,
            project,
            escalations=[{"at_percent": 100, "action": "notify", "user_id": str(who.id)}],
        )
        await desk_clock.start_clocks(session, issue.id)
        row = await _clock(session, issue, policy)
        assert row is not None
        row.target_at = datetime.now(UTC) - timedelta(hours=1)
        await session.flush()

        captured: list[object] = []
        real = session.execute

        async def spy(statement: object, *args: object, **kwargs: object) -> object:
            captured.append(statement)
            return await real(statement, *args, **kwargs)  # type: ignore[arg-type]

        session.execute = spy  # type: ignore[method-assign]
        try:
            assert len(await desk_clock.sweep_escalations(session)) == 1
        finally:
            session.execute = real  # type: ignore[method-assign]

        (sql,) = [text for text in map(self._sql, captured) if "FOR UPDATE" in text]
        assert "SKIP LOCKED" in sql
        # **정책은 안 잠근다.** 여러 클럭이 함께 보는 행이라 같이 잠그면
        # 스윕끼리 서로를 막는다.
        assert "OF SLA_CLOCK" in sql


class TestSweepingForBreaches:
    async def test_it_finds_a_clock_past_its_target(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        project, issue, _ = await _ticket(session)
        policy = await _policy(session, project)
        await desk_clock.start_clocks(session, issue.id)
        row = await _clock(session, issue, policy)
        assert row is not None
        row.target_at = datetime.now(UTC) - timedelta(minutes=1)
        await session.flush()

        found = await desk_clock.sweep_breaches(session)
        assert [c.issue_id for c in found] == [issue.id]
        assert row.breached_at is not None

    async def test_it_does_not_report_the_same_breach_twice(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        """`breached_at` 은 "위반인가" 가 아니라 "알렸는가" 다."""
        project, issue, _ = await _ticket(session)
        policy = await _policy(session, project)
        await desk_clock.start_clocks(session, issue.id)
        row = await _clock(session, issue, policy)
        assert row is not None
        row.target_at = datetime.now(UTC) - timedelta(minutes=1)
        await session.flush()

        assert len(await desk_clock.sweep_breaches(session)) == 1
        assert await desk_clock.sweep_breaches(session) == []

    async def test_a_paused_clock_is_not_a_breach(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        """**이 시험이 이 클래스의 이유다.** 고객 답변을 기다리는 티켓이
        저절로 위반되면 그건 아무도 잘못하지 않은 위반이다."""
        project, issue, _ = await _ticket(session)
        policy = await _policy(session, project)
        await desk_clock.start_clocks(session, issue.id)
        row = await _clock(session, issue, policy)
        assert row is not None
        row.target_at = datetime.now(UTC) - timedelta(minutes=1)
        row.paused_at = datetime.now(UTC) - timedelta(hours=2)
        await session.flush()

        assert await desk_clock.sweep_breaches(session) == []

    async def test_a_completed_clock_is_not_a_breach(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        """이미 지킨 약속이 나중에 위반으로 잡히면 지표가 뒤집힌다."""
        project, issue, _ = await _ticket(session)
        policy = await _policy(session, project)
        await desk_clock.start_clocks(session, issue.id)
        row = await _clock(session, issue, policy)
        assert row is not None
        row.target_at = datetime.now(UTC) - timedelta(hours=2)
        row.completed_at = datetime.now(UTC) - timedelta(hours=3)
        await session.flush()

        assert await desk_clock.sweep_breaches(session) == []


class TestTheTrash:
    """휴지통에 간 티켓이 늦었다고 부를 사람은 없다."""

    async def test_it_is_neither_a_breach_nor_escalated(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        who = await _person(session)
        project, issue, _ = await _ticket(session)
        policy = await _policy(
            session,
            project,
            escalations=[{"at_percent": 100, "action": "notify", "user_id": str(who.id)}],
        )
        await desk_clock.start_clocks(session, issue.id)
        row = await _clock(session, issue, policy)
        assert row is not None
        row.target_at = datetime.now(UTC) - timedelta(hours=1)
        issue.archived_at = utcnow()
        await session.flush()

        assert await desk_clock.sweep_breaches(session) == []
        assert await desk_clock.sweep_escalations(session) == []


class TestPausing:
    async def test_it_pauses_in_a_named_state_and_resumes_out_of_it(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        """일시정지는 **상태 id** 로 정한다 — 이름도 category 도 아니다."""
        project, issue, _ = await _ticket(session)
        state_id = issue.state_id
        policy = await _policy(session, project, pause_state_ids=[state_id])
        await desk_clock.start_clocks(session, issue.id)

        # 이 상태로 들어오면 멈춘다.
        await desk_clock.on_transition(session, issue.id, to_state_category="todo")
        row = await _clock(session, issue, policy)
        assert row is not None and row.paused_at is not None

        # 다른 상태로 나가면 다시 돈다. 상태를 실제로 바꿔 준다.
        other = WorkflowState(
            workflow_id=(await session.get(Workflow, (await _workflow_id(session, issue)))).id,
            name="In Progress",
            category="in_progress",
            position=1,
            is_initial=False,
        )
        session.add(other)
        await session.flush()
        issue.state_id = other.id
        await session.flush()

        # **기다린 만큼이 진짜로 더해지는지 본다.**
        #
        # 여기 있던 `paused_seconds >= 0` 은 아무것도 안 지켰다. 그건 카운터라
        # 늘 참이고, 멈춤 계산을 통째로 빼도 초록이었다. 멈춘 시각을 두 시간
        # 뒤로 돌려 놓고 그만큼이 더해지는지 — 그리고 목표도 같이 밀리는지 —
        # 를 본다. 달력은 `ALWAYS_OPEN` 이라 실제 경과가 곧 업무 시간이다.
        row.paused_at = utcnow() - timedelta(hours=2)
        target_before = row.target_at
        await session.flush()

        await desk_clock.on_transition(session, issue.id, to_state_category="in_progress")
        assert row.paused_at is None
        assert 2 * HOUR <= row.paused_seconds <= 2 * HOUR + 2, row.paused_seconds
        # 목표가 그만큼 밀려야 한다. 안 밀리면 고객을 기다린 시간이 그대로
        # 깎이고, 답하자마자 위반인 티켓이 나온다.
        moved = (row.target_at - target_before).total_seconds()
        assert abs(moved - row.paused_seconds) < 2, (moved, row.paused_seconds)

    @pytest.mark.parametrize(
        "resumed_at",
        [
            # 서울 21:30 — 목표(23:30)가 밀리면서 자정을 넘는다.
            datetime(2026, 9, 7, 12, 30, tzinfo=UTC),
            # 서울 00:30 — 기다린 두 시간이 자정을 걸친다.
            datetime(2026, 9, 7, 15, 30, tzinfo=UTC),
            # 서울 12:00 — 자정과 상관없다.
            datetime(2026, 9, 7, 3, 0, tzinfo=UTC),
        ],
    )
    async def test_the_wait_is_the_same_at_any_hour(
        self, session: AsyncSession, permissions: PermissionService, resumed_at: datetime
    ) -> None:
        """시각을 못 박아 본다. 실제 시계로만 보면 어느 시각에만 틀리는 것을
        그 시각에 돌린 사람만 만난다."""
        project, issue, _ = await _ticket(session, created_at=resumed_at - timedelta(hours=2))
        policy = await _policy(session, project, pause_state_ids=[issue.state_id])
        await desk_clock.start_clocks(session, issue.id)
        await desk_clock.on_transition(
            session, issue.id, to_state_category="todo", at=resumed_at - timedelta(hours=2)
        )
        row = await _clock(session, issue, policy)
        assert row is not None
        before = row.target_at
        issue.state_id = (await _other_state(session, issue)).id
        await session.flush()

        await desk_clock.on_transition(
            session, issue.id, to_state_category="in_progress", at=resumed_at
        )
        assert row.paused_seconds == 2 * HOUR
        assert row.target_at - before == timedelta(hours=2)


class TestALateWorker:
    """**워커가 밀린 시간은 상담원의 잘못이 아니다.** 시계는 일이 일어난
    시각으로 움직인다 — 처리한 시각으로 재면 워커가 다섯 시간 멈춘 날의 티켓이
    전부 위반이 되고, 리포트가 그것을 그대로 센다."""

    MADE = datetime(2026, 9, 7, 1, 0, tzinfo=UTC)

    async def _event(
        self, session: AsyncSession, issue: Issue, event_type: str, payload: dict[str, Any]
    ) -> EventEnvelope:
        return EventEnvelope(
            id=new_id(),
            event_type=event_type,
            aggregate_type="issue",
            aggregate_id=issue.id,
            payload=payload,
        )

    async def test_a_reply_counts_from_when_it_was_written(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        project, issue, _ = await _ticket(session, created_at=self.MADE)
        policy = await _policy(session, project, seconds=4 * HOUR)
        await desk_clock.start_clocks(session, issue.id)
        agent = await _person(session)
        replied = self.MADE + timedelta(minutes=10)

        envelope = await self._event(
            session, issue, "issue.commented", {"actor_id": str(agent.id), "is_internal": False}
        )
        ctx = desk_clock.ClockContext(session, occurred_at=replied)
        assert await desk_clock.handle_desk_event(ctx, envelope) == 1
        row = await _clock(session, issue, policy)
        assert row is not None and row.completed_at is not None
        assert row.completed_at == replied
        assert row.completed_at < row.target_at

    async def _pause_and_resume(
        self, session: AsyncSession, *, resume_is_waiting: bool
    ) -> tuple[SlaClock, datetime]:
        """멈췄다 한 시간 뒤 다시 돈 티켓. 워커는 둘 다 지난 뒤에 첫 이벤트를 본다."""
        project, issue, _ = await _ticket(session, created_at=self.MADE)
        waiting = issue.state_id
        policy = await _policy(session, project, pause_state_ids=[waiting])
        await desk_clock.start_clocks(session, issue.id)
        moved_on = await _other_state(session, issue)
        issue.state_id = moved_on.id
        paused, resumed = self.MADE + timedelta(hours=1), self.MADE + timedelta(hours=2)
        later = OutboxEvent(
            aggregate_type="issue",
            aggregate_id=issue.id,
            event_type="issue.transitioned",
            payload={},
            created_at=resumed,
            published_at=None if resume_is_waiting else utcnow(),
        )
        session.add(later)
        await session.flush()
        for state_id, category, at in (
            (waiting, "todo", paused),
            (moved_on.id, "in_progress", resumed),
        ):
            envelope = await self._event(
                session,
                issue,
                "issue.transitioned",
                {"to_state_id": str(state_id), "to_state_category": category},
            )
            await desk_clock.handle_desk_event(
                desk_clock.ClockContext(session, occurred_at=at), envelope
            )
            if not resume_is_waiting:
                break
        row = await _clock(session, issue, policy)
        assert row is not None
        return row, self.MADE

    async def test_a_wait_that_is_already_over_still_counts(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        """워커가 멈춘 사이 티켓이 멈췄다 다시 돌았다. 지금 상태만 보면 그
        멈춤은 없던 일이 되고, 고객을 기다린 시간이 SLA 에서 깎인다."""
        row, made = await self._pause_and_resume(session, resume_is_waiting=True)
        assert row.paused_at is None
        assert row.paused_seconds == HOUR
        assert row.target_at == made + timedelta(hours=5)

    async def test_a_retried_pause_does_not_stop_the_clock_for_good(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        """멈춤 이벤트가 실패해 **다시 도는 이동보다 늦게** 왔다. 그대로 멈추면
        다시 돌릴 이벤트가 없다."""
        row, _ = await self._pause_and_resume(session, resume_is_waiting=False)
        assert row.paused_at is None


async def _other_state(session: AsyncSession, issue: Issue) -> WorkflowState:
    row = WorkflowState(
        workflow_id=await _workflow_id(session, issue),
        name="In Progress",
        category="in_progress",
        position=1,
        is_initial=False,
    )
    session.add(row)
    await session.flush()
    return row


async def _person(session: AsyncSession) -> User:
    row = User(email=f"a-{new_id()}@example.com", display_name="상담원", status="active")
    session.add(row)
    await session.flush()
    return row


async def _workflow_id(session: AsyncSession, issue: Issue) -> UUID:
    issue_type = await session.get(IssueType, issue.type_id)
    assert issue_type is not None
    return issue_type.workflow_id


async def _count_clocks(session: AsyncSession) -> int:
    return len(list((await session.execute(select(SlaClock))).scalars().all()))


class TestEscalation:
    """조건을 지난 규칙을 실행한다 (C5).

    **이 층이 붙잡는 것은 "한 번만" 이다.** 규칙을 고르는 계산은
    `test_desk_sla.py` 가 순수 함수로 이미 본다 — 여기는 표시가 실제로
    저장되는지, 그래서 다음 스윕이 같은 규칙을 다시 돌리지 않는지를 본다.
    """

    async def _overdue(
        self,
        session: AsyncSession,
        escalations: list[dict[str, object]],
        *,
        consumed_ratio: float = 1.5,
    ) -> tuple[Issue, SlaPolicy, SlaClock]:
        """목표를 `consumed_ratio` 배 쓴 클럭 하나. 달력은 항상 열려 있다.

        시계를 기다리지 않고 목표 시각을 당긴다 — 소비율은 남은 시간에서
        거꾸로 나오므로 목표 시각을 옮기는 것으로 만들 수 있다.
        """
        project, issue, _ = await _ticket(session)
        policy = await _policy(session, project, escalations=escalations)
        await desk_clock.start_clocks(session, issue.id)
        row = await _clock(session, issue, policy)
        assert row is not None
        goal = row.goal_seconds
        row.target_at = datetime.now(UTC) - timedelta(seconds=goal * (consumed_ratio - 1))
        await session.flush()
        return issue, policy, row

    async def test_the_clock_records_the_promise_it_was_given(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        """`goal_seconds` 가 없으면 "목표의 몇 %" 를 잴 수 없다. `target_at`
        에서 거꾸로 계산하려면 달력이 필요하고, 멈춤으로 목표가 밀린 뒤에는
        원래 약속이 얼마였는지 알 수 없다."""
        project, issue, _ = await _ticket(session)
        policy = await _policy(session, project, seconds=4 * HOUR)
        await desk_clock.start_clocks(session, issue.id)
        row = await _clock(session, issue, policy)
        assert row is not None
        assert row.goal_seconds == 4 * HOUR

    async def test_a_passed_rule_runs(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        who = await _person(session)
        _, _, clock = await self._overdue(
            session, [{"at_percent": 100, "action": "notify", "user_id": str(who.id)}]
        )
        done = await desk_clock.sweep_escalations(session)
        assert [item.rule.key for item in done] == ["100:notify"]
        # 실제로 몇 %에서 돌았는가. 규칙의 조건이 아니다.
        assert done[0].at_percent >= 100
        assert clock.escalated == ["100:notify"]

    async def test_it_runs_only_once(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        """**이 시험이 이 클래스의 이유다.** 스윕은 15초마다 돈다."""
        who = await _person(session)
        await self._overdue(
            session, [{"at_percent": 100, "action": "notify", "user_id": str(who.id)}]
        )
        assert len(await desk_clock.sweep_escalations(session)) == 1
        assert await desk_clock.sweep_escalations(session) == []

    async def test_a_rule_that_has_not_come_yet_does_not_run(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        who = await _person(session)
        await self._overdue(
            session,
            [{"at_percent": 100, "action": "notify", "user_id": str(who.id)}],
            consumed_ratio=0.1,
        )
        assert await desk_clock.sweep_escalations(session) == []

    async def test_a_paused_clock_is_not_escalated(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        """고객 답변을 기다리는 동안 %가 올라 담당자가 호출되면, 우리가 안 한
        일이 아닌데 부르는 것이다."""
        who = await _person(session)
        _, _, clock = await self._overdue(
            session, [{"at_percent": 100, "action": "notify", "user_id": str(who.id)}]
        )
        clock.paused_at = datetime.now(UTC)
        await session.flush()
        assert await desk_clock.sweep_escalations(session) == []

    async def test_a_completed_clock_is_not_escalated(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        """이미 응답한 티켓에 "응답이 늦습니다" 가 가면 그 알림은 다음부터
        무시된다."""
        who = await _person(session)
        _, _, clock = await self._overdue(
            session, [{"at_percent": 100, "action": "notify", "user_id": str(who.id)}]
        )
        clock.completed_at = datetime.now(UTC)
        await session.flush()
        assert await desk_clock.sweep_escalations(session) == []

    async def test_raise_priority_actually_raises_it(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        issue, _, _ = await self._overdue(
            session, [{"at_percent": 100, "action": "raise_priority", "priority": 1}]
        )
        assert len(await desk_clock.sweep_escalations(session)) == 1
        await session.refresh(issue)
        # **1 이 가장 높다.** 5 로 "올리는" 규칙은 급한 티켓을 맨 뒤로 보낸다.
        assert issue.priority == 1

    async def test_it_never_lowers_a_priority_someone_raised(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        """규칙은 "적어도 이만큼" 을 뜻한다. 사람이 더 높게 올려 둔 티켓을
        규칙이 끌어내리면 그 판단이 조용히 뒤집힌다."""
        project, issue, _ = await _ticket(session, priority=1)
        policy = await _policy(
            session,
            project,
            escalations=[{"at_percent": 100, "action": "raise_priority", "priority": 2}],
        )
        await desk_clock.start_clocks(session, issue.id)
        row = await _clock(session, issue, policy)
        assert row is not None
        row.target_at = datetime.now(UTC) - timedelta(hours=1)
        await session.flush()

        await desk_clock.sweep_escalations(session)
        await session.refresh(issue)
        assert issue.priority == 1

    async def test_raising_the_priority_leaves_a_trace(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        """안 남기면 담당자는 자기가 안 만진 값이 바뀐 것을 보고 이유를 찾을
        수 없다. `actor_id` 는 비운다 — 사람이 한 일이 아니다."""
        from ieum.modules.issues.models import IssueHistory

        project, issue, _ = await _ticket(session, priority=2)
        policy = await _policy(
            session,
            project,
            escalations=[{"at_percent": 100, "action": "raise_priority", "priority": 1}],
        )
        await desk_clock.start_clocks(session, issue.id)
        row = await _clock(session, issue, policy)
        assert row is not None
        row.target_at = datetime.now(UTC) - timedelta(hours=1)
        await session.flush()
        await desk_clock.sweep_escalations(session)

        entries = list(
            (await session.execute(select(IssueHistory).where(IssueHistory.issue_id == issue.id)))
            .scalars()
            .all()
        )
        changes = [c for entry in entries for c in entry.changes if c.get("field") == "priority"]
        assert changes == [{"field": "priority", "from": "2", "to": "1"}]
        assert all(entry.actor_id is None for entry in entries)

    async def test_two_passed_rules_both_run_in_one_sweep(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        """워커가 한동안 멈춰 있었으면 두 조건을 같은 주기에 지나친다. 하나만
        하고 나머지를 버리면 우선순위를 올리는 규칙이 사라진다."""
        who = await _person(session)
        await self._overdue(
            session,
            [
                {"at_percent": 50, "action": "notify", "user_id": str(who.id)},
                {"at_percent": 100, "action": "raise_priority", "priority": 5},
            ],
            consumed_ratio=2.0,
        )
        done = await desk_clock.sweep_escalations(session)
        assert [item.rule.at_percent for item in done] == [50, 100]

    async def test_finished_clocks_do_not_crowd_out_a_new_one(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        """**규칙을 다 돌린 클럭이 상한만큼 쌓이면 새 클럭이 영원히 안 돌았다.**

        위반한 채 열려 있는 티켓은 규칙을 다 돌린 뒤에도 "안 끝나고 안 멈춘"
        클럭이다. 스윕은 `target_at` 순으로 상한(200)만큼 집으므로 그런
        클럭이 늘 맨 앞에 오고, 그것이 상한만큼 쌓인 날부터 스윕은 할 일 없는
        묶음만 읽고 끝났다. 상한을 작게 주어 그 날을 만든다.
        """
        who = await _person(session)
        rules = [{"at_percent": 100, "action": "notify", "user_id": str(who.id)}]
        for _ in range(3):
            # 오래전에 위반했고 규칙은 이미 돌았다. 목표가 더 과거라 맨 앞에 온다.
            _, _, old = await self._overdue(session, rules, consumed_ratio=5.0)
            old.escalated = ["100:notify"]
        await session.flush()
        issue, _, _ = await self._overdue(session, rules, consumed_ratio=1.5)

        done = await desk_clock.sweep_escalations(session, limit=2)
        assert [item.clock.issue_id for item in done] == [issue.id]

    async def test_clocks_without_a_recorded_goal_do_not_crowd_out_a_new_one(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        """목표 컬럼이 생기기 전에 걸린 클럭(`goal_seconds = 0`)은 소비율이 늘
        0 이라 어떤 규칙도 안 걸린다. 그런 클럭도 묶음의 자리를 차지하면 안
        된다."""
        who = await _person(session)
        rules = [{"at_percent": 100, "action": "notify", "user_id": str(who.id)}]
        for _ in range(3):
            _, _, legacy = await self._overdue(session, rules, consumed_ratio=5.0)
            legacy.goal_seconds = 0
        await session.flush()
        issue, _, _ = await self._overdue(session, rules, consumed_ratio=1.5)

        done = await desk_clock.sweep_escalations(session, limit=2)
        assert [item.clock.issue_id for item in done] == [issue.id]

    async def test_rules_not_due_yet_do_not_crowd_out_a_new_one(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        """남은 규칙이 있어도 **아직 때가 아니면** 할 일이 아니다. 500% 를
        기다리는 오래된 위반이 상한만큼 쌓이면 새 티켓의 규칙이 안 돌았다."""
        who = await _person(session)
        for _ in range(3):
            await self._overdue(
                session,
                [{"at_percent": 500, "action": "notify", "user_id": str(who.id)}],
                consumed_ratio=2.0,
            )
        issue, _, _ = await self._overdue(
            session,
            [{"at_percent": 50, "action": "notify", "user_id": str(who.id)}],
            consumed_ratio=0.8,
        )

        done = await desk_clock.sweep_escalations(session, limit=2)
        assert [item.clock.issue_id for item in done] == [issue.id]

    async def test_a_clock_with_a_rule_still_to_come_is_still_looked_at(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        """빼는 것은 **할 일이 하나도 안 남은** 클럭뿐이다. 75% 를 돌린 클럭은
        100% 가 남아 있으므로 계속 집혀야 한다."""
        who = await _person(session)
        _, _, clock = await self._overdue(
            session,
            [
                {"at_percent": 75, "action": "notify", "user_id": str(who.id)},
                {"at_percent": 100, "action": "raise_priority", "priority": 5},
            ],
            consumed_ratio=1.5,
        )
        clock.escalated = ["75:notify"]
        await session.flush()

        done = await desk_clock.sweep_escalations(session)
        assert [item.rule.key for item in done] == ["100:raise_priority"]
        assert clock.escalated == ["75:notify", "100:raise_priority"]

    async def test_a_policy_without_rules_is_not_even_looked_at(
        self, session: AsyncSession, permissions: PermissionService
    ) -> None:
        """티켓이 쌓이면 이 조건이 없는 스윕은 클럭 전체를 읽고 달력을
        파싱한다."""
        await self._overdue(session, [])
        assert await desk_clock.sweep_escalations(session) == []
