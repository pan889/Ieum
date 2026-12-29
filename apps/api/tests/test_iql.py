"""IQL 파서·컴파일러·검색.

컴파일된 SQL 이 실제로 도는지까지 본다. 문자열만 비교하면
"그럴듯한 SQL 을 만들었지만 Postgres 가 거부하는" 경우를 놓친다.
"""

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast
from uuid import UUID

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from ieum.core.context import Actor
from ieum.core.ids import new_id
from ieum.core.pagination import PageRequest
from ieum.core.permissions import Acl, PermissionService, Scope
from ieum.core.time import utcnow
from ieum.modules.identity.models import User
from ieum.modules.issues import permissions as perms
from ieum.modules.issues.iql import errors as iql_errors
from ieum.modules.issues.iql.ast import And, Comparison, Not, Operator, Or
from ieum.modules.issues.iql.parser import parse
from ieum.modules.issues.iql.registry import FunctionContext
from ieum.modules.issues.iql.suggest import Suggestion
from ieum.modules.issues.models import (
    FieldDefinition,
    IssueFieldValue,
    IssueType,
    SecurityLevel,
    Workflow,
    WorkflowState,
)
from ieum.modules.issues.search import SavedFilterService, SearchService, field_catalog
from ieum.modules.issues.service import IssueService, NewIssue
from ieum.modules.issues.workflow import DEFAULT_WORKFLOW_STATES
from ieum.modules.org.models import Project, Role
from ieum.modules.org.repository import OrgPermissionResolver, RoleRepository

# ── 파서 (DB 불필요) ─────────────────────────────────────────────


class TestParser:
    def test_empty_query_has_no_condition(self) -> None:
        assert parse("   ").where is None

    def test_single_condition_is_not_wrapped(self) -> None:
        """Or(And(x)) 같은 껍데기는 컴파일러와 테스트를 둘 다 어렵게 만든다."""
        assert isinstance(parse("project = IEUM").where, Comparison)

    def test_and_or_precedence(self) -> None:
        """AND 가 OR 보다 강하게 묶인다."""
        node = parse("a = 1 OR b = 2 AND c = 3").where
        assert isinstance(node, Or)
        assert isinstance(node.operands[1], And)

    def test_parentheses_override_precedence(self) -> None:
        node = parse("(a = 1 OR b = 2) AND c = 3").where
        assert isinstance(node, And)
        assert isinstance(node.operands[0], Or)

    def test_not(self) -> None:
        assert isinstance(parse("NOT project = IEUM").where, Not)

    def test_keywords_are_case_insensitive(self) -> None:
        assert isinstance(parse("a = 1 and b = 2").where, And)
        assert isinstance(parse("a = 1 AnD b = 2").where, And)

    @pytest.mark.parametrize(
        "text,expected",
        [
            ("a = 1", Operator.EQ),
            ("a != 1", Operator.NE),
            ("a > 1", Operator.GT),
            ("a >= 1", Operator.GTE),
            ("a < 1", Operator.LT),
            ("a <= 1", Operator.LTE),
            ('a ~ "x"', Operator.CONTAINS),
            ('a !~ "x"', Operator.NOT_CONTAINS),
            ("a IN (1, 2)", Operator.IN),
            ("a NOT IN (1, 2)", Operator.NOT_IN),
        ],
    )
    def test_operators(self, text: str, expected: Operator) -> None:
        node = parse(text).where
        assert isinstance(node, Comparison) and node.operator is expected

    def test_custom_field_syntax(self) -> None:
        node = parse('cf["severity"] = high').where
        assert isinstance(node, Comparison)
        assert node.field.is_custom and node.field.custom_key == "severity"

    def test_order_by(self) -> None:
        query = parse("project = IEUM ORDER BY priority DESC, updated ASC")
        assert [(k.field.name, k.direction.value) for k in query.order_by] == [
            ("priority", "desc"),
            ("updated", "asc"),
        ]

    def test_quoted_strings_keep_spaces(self) -> None:
        node = parse('status = "In Progress"').where
        assert isinstance(node, Comparison)
        assert node.value.value == "In Progress"  # type: ignore[union-attr]

    def test_numbers_are_numbers_not_barewords(self) -> None:
        node = parse("priority > 3").where
        assert isinstance(node, Comparison)
        assert node.value.value == 3  # type: ignore[union-attr]

    def test_syntax_error_carries_offset(self) -> None:
        with pytest.raises(iql_errors.IQLError) as exc:
            parse("project = ")
        assert exc.value.code == "iql.syntax_error"
        assert exc.value.details["offset"] > 0

    @pytest.mark.parametrize(
        "text",
        [
            'status WAS "In Progress"',
            'status WAS NOT "Open"',
            'status WAS IN ("Open", "Closed")',
            "assignee CHANGED",
            'assignee CHANGED FROM "a" TO "b"',
            'status WAS "Open" DURING (2026-01-01, 2026-02-01)',
            "priority CHANGED AFTER 2026-01-01",
            "priority CHANGED BEFORE 2026-01-01",
        ],
    )
    def test_history_operators_parse(self, text: str) -> None:
        """이력 연산자는 M5 에 열렸다 (`iql/history.py`).

        전에는 파서가 원문에서 `WAS|CHANGED` 를 찾아 "M5 예정" 으로 거절했다.
        그 자리를 문법으로 갈아 끼웠고, 문법이 LALR 충돌을 안 낸다는 것도
        여기서 함께 확인한다 — 예전 주석이 걱정했던 것이다.
        """
        assert parse(text).where is not None

    def test_overlong_query_rejected(self) -> None:
        with pytest.raises(iql_errors.IQLError):
            parse("a = 1 AND " * 500)

    @pytest.mark.parametrize(
        "text",
        [
            "(" * 200 + "priority = 1" + ")" * 200,
            "NOT " * 600 + "priority = 1",
            "(NOT " * 120 + "priority = 1" + ")" * 120,
        ],
        ids=["parentheses", "not", "mixed"],
    )
    def test_deep_nesting_is_a_syntax_error_not_a_crash(self, text: str) -> None:
        """**길이 상한 안에서도 2천 겹은 들어간다.** 파스 트리를 AST 로 옮기는
        일과 컴파일은 재귀라서, 막지 않으면 `RecursionError` 가 500 으로 나간다.
        사람이 고칠 수 있게 다른 문법 오류와 같은 400 으로 낸다."""
        assert len(text) <= 4000
        with pytest.raises(iql_errors.IQLError) as exc:
            parse(text)
        assert exc.value.code == "iql.syntax_error"
        assert "offset" in exc.value.details

    def test_nesting_up_to_the_limit_still_parses_and_compiles(self) -> None:
        from ieum.modules.issues.iql.parser import MAX_NESTING

        text = "(" * MAX_NESTING + "priority = 1" + ")" * MAX_NESTING
        assert isinstance(parse(text).where, Comparison)
        compile_only("NOT " * MAX_NESTING + "priority = 1")


# ── 컴파일 검증 (DB 불필요) ──────────────────────────────────────


def compile_only(text: str) -> None:
    from ieum.modules.issues.iql.compiler import compile_query

    compile_query(
        parse(text),
        acl=Acl(permission=perms.ISSUE_VIEW, is_global=True),
        ctx=FunctionContext(actor_id=new_id()),
    )


class TestValidation:
    def test_unknown_field_suggests_close_match(self) -> None:
        with pytest.raises(iql_errors.IQLError) as exc:
            compile_only("assigne = x")
        assert exc.value.code == "iql.unknown_field"
        assert "assignee" in exc.value.details["suggestions"]

    def test_unknown_function_suggests(self) -> None:
        with pytest.raises(iql_errors.IQLError) as exc:
            compile_only("assignee = currentUsr()")
        assert exc.value.code == "iql.unknown_function"
        assert "currentUser" in exc.value.details["suggestions"]

    def test_a_date_literal_and_a_date_function_can_share_a_window(self) -> None:
        """**여기서 500 이 났다.**

        `2026-01-01` 은 `date` 로, `now()` 는 tz 가 붙은 `datetime` 으로 온다.
        둘을 그대로 견주면 파이썬이 `TypeError` 를 내는데 그건 `IQLError` 가
        아니라서 400 이 아니라 500 이 됐다 — 문법도 필드도 맞는 질의인데
        에디터는 어디가 틀렸는지 못 보여 주고, 저장 필터에 넣어 두면 열
        때마다 터진다.
        """
        compile_only("status CHANGED DURING (2026-01-01, now())")
        compile_only("status CHANGED DURING (now(), 2099-01-01)")
        compile_only("status CHANGED DURING (startOfDay(), 2099-01-01)")

    def test_a_backwards_window_is_still_rejected(self) -> None:
        """앞뒤 검사를 없애서 통과시킨 것이 아니다."""
        with pytest.raises(iql_errors.IQLError) as exc:
            compile_only("status CHANGED DURING (2026-01-01, 2025-01-01)")
        assert exc.value.code == "iql.invalid_value"

    def test_operator_not_allowed_for_type(self) -> None:
        """상태 이름에 부등호는 의미가 없다."""
        with pytest.raises(iql_errors.IQLError) as exc:
            compile_only("status > x")
        assert exc.value.code == "iql.operator_not_allowed"
        assert "=" in exc.value.details["allowed"]

    def test_operator_error_points_at_the_operator(self) -> None:
        """조건 전체를 가리키면 "이 줄 어딘가" 로만 읽힌다. 고쳐야 할 글자를
        집어 줘야 에디터가 그 자리를 골라 줄 수 있다."""
        source = "priority = 1 AND archived > 3"
        with pytest.raises(iql_errors.IQLError) as exc:
            compile_only(source)
        details = exc.value.details
        assert source[details["offset"] : details["offset"] + details["length"]] == ">"

    def test_custom_field_operator_error_points_at_the_operator(self) -> None:
        source = 'cf["severity"] >= 3'
        with pytest.raises(iql_errors.IQLError) as exc:
            compile_only(source)
        details = exc.value.details
        assert source[details["offset"] : details["offset"] + details["length"]] == ">="

    def test_number_field_rejects_text(self) -> None:
        with pytest.raises(iql_errors.IQLError) as exc:
            compile_only("priority = high")
        assert exc.value.code == "iql.invalid_value"

    def test_date_field_rejects_garbage(self) -> None:
        with pytest.raises(iql_errors.IQLError):
            compile_only("due = notadate")

    def test_date_field_accepts_iso_and_functions(self) -> None:
        compile_only("due = 2026-09-06")
        compile_only("due <= endOfWeek()")
        compile_only("due >= startOfMonth(-1)")

    def test_function_arity_checked(self) -> None:
        with pytest.raises(iql_errors.IQLError) as exc:
            compile_only("assignee = currentUser(1)")
        assert exc.value.code == "iql.invalid_value"

    def test_function_return_type_checked(self) -> None:
        """날짜 함수를 사용자 필드에 쓰면 막는다."""
        with pytest.raises(iql_errors.IQLError):
            compile_only("assignee = now()")

    def test_in_requires_a_list(self) -> None:
        with pytest.raises(iql_errors.IQLError) as exc:
            compile_only("priority IN 3")
        assert exc.value.code == "iql.invalid_value"

    def test_empty_check_rejected_on_non_nullable(self) -> None:
        with pytest.raises(iql_errors.IQLError):
            compile_only("summary IS EMPTY")

    def test_unsortable_field_rejected(self) -> None:
        with pytest.raises(iql_errors.IQLError):
            compile_only("priority = 1 ORDER BY labels")

    def test_custom_field_sort_unsupported(self) -> None:
        with pytest.raises(iql_errors.IQLError) as exc:
            compile_only('priority = 1 ORDER BY cf["team"]')
        assert exc.value.code == "iql.unsupported"

    def test_errors_always_carry_position(self) -> None:
        for text in ["assigne = x", "status > x", "priority = high"]:
            with pytest.raises(iql_errors.IQLError) as exc:
                compile_only(text)
            assert "offset" in exc.value.details
            assert "length" in exc.value.details

    def test_unresolved_project_key_is_an_error_not_empty_result(self) -> None:
        """오타 난 프로젝트 키를 조용히 삼키면 "왜 결과가 없지"가 된다."""
        with pytest.raises(iql_errors.IQLError) as exc:
            compile_only("project = NOSUCHPROJECT")
        assert exc.value.code == "iql.invalid_value"
        assert exc.value.details["project"] == "NOSUCHPROJECT"

    def test_project_sort_is_out_of_scope_for_now(self) -> None:
        """키로 정렬하려면 org 테이블 조인이 필요해 모듈 경계를 넘는다."""
        with pytest.raises(iql_errors.IQLError):
            compile_only("priority = 1 ORDER BY project")

    def test_field_catalog_is_complete(self) -> None:
        catalog = {f["name"] for f in field_catalog()}
        assert {"project", "status", "assignee", "due", "labels"} <= catalog


# ── 실행 (실제 DB) ───────────────────────────────────────────────


@pytest.fixture
def permissions() -> PermissionService:
    return PermissionService(resolver=OrgPermissionResolver(), step_up_window_seconds=300)


@pytest_asyncio.fixture
async def fixture_set(
    session: AsyncSession, permissions: PermissionService
) -> AsyncIterator[dict[str, object]]:
    """검색용 데이터 한 벌: 프로젝트 1, 사용자 2, 이슈 4."""
    workflow = Workflow(name=f"WF-{secrets.token_hex(4)}")
    session.add(workflow)
    await session.flush()
    states: dict[str, WorkflowState] = {}
    for position, (name, category, is_initial) in enumerate(DEFAULT_WORKFLOW_STATES):
        state = WorkflowState(
            workflow_id=workflow.id,
            name=name,
            category=category,
            position=position,
            is_initial=is_initial,
        )
        session.add(state)
        states[name] = state
    await session.flush()

    issue_type = IssueType(
        project_id=None, name=f"Task-{secrets.token_hex(3)}", workflow_id=workflow.id
    )
    session.add(issue_type)
    project = Project(key=f"Q{secrets.token_hex(3).upper()}", name="Query Test")
    session.add(project)
    owner = User(email=f"o-{new_id()}@e.com", display_name="Owner", status="active")
    other = User(email=f"x-{new_id()}@e.com", display_name="Other", status="active")
    session.add_all([owner, other])
    await session.flush()

    session.add(
        FieldDefinition(
            key="severity",
            name="Severity",
            kind="select",
            config={"options": ["low", "high"]},
        )
    )
    await session.flush()

    repo = RoleRepository(session)
    role = Role(name=f"r-{secrets.token_hex(4)}", scope_kind="project")
    repo.add(role)
    await session.flush()
    for permission in (perms.ISSUE_VIEW, perms.ISSUE_CREATE, perms.ISSUE_ASSIGN):
        repo.grant(role.id, permission)
    for principal in (owner.id, other.id):
        repo.assign(
            role_id=role.id,
            scope=Scope.project(project.id),
            principal_kind="user",
            principal_id=principal,
        )
    await session.flush()

    actor = Actor(user_id=owner.id, email=owner.email, is_active=True, mfa_satisfied_at=utcnow())
    service = IssueService(session, permissions)
    today = datetime.now(UTC).date()

    made = {}
    made["a"] = await service.create(
        actor,
        NewIssue(
            project_id=project.id,
            type_id=issue_type.id,
            summary="로그인 실패",
            priority=1,
            assignee_id=owner.id,
            labels=["urgent", "auth"],
            due_date=today,
            custom_fields={"severity": "high"},
        ),
    )
    made["b"] = await service.create(
        actor,
        NewIssue(
            project_id=project.id,
            type_id=issue_type.id,
            summary="느린 검색",
            priority=3,
            assignee_id=other.id,
            labels=["perf"],
            due_date=today + timedelta(days=30),
            custom_fields={"severity": "low"},
        ),
    )
    made["c"] = await service.create(
        actor,
        NewIssue(project_id=project.id, type_id=issue_type.id, summary="담당자 없음", priority=5),
    )
    made["d"] = await service.create(
        actor,
        NewIssue(
            project_id=project.id,
            type_id=issue_type.id,
            summary="완료 예정",
            priority=2,
            labels=["urgent"],
        ),
    )
    await session.flush()

    yield {
        "project": project,
        "owner": owner,
        "other": other,
        "actor": actor,
        "issues": made,
        "states": states,
        "type": issue_type,
    }


async def run(
    session: AsyncSession,
    permissions: PermissionService,
    actor: Actor,
    iql: str,
    *,
    limit: int = 50,
) -> set[str]:
    page = await SearchService(session, permissions).search(actor, iql, PageRequest(limit=limit))
    return {i.summary for i in page.items}


@pytest.mark.integration
class TestExecution:
    async def test_no_condition_returns_visible_issues(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        actor = fixture_set["actor"]
        assert len(await run(session, permissions, actor, "")) == 4  # type: ignore[arg-type]

    async def test_project_filter(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        project = fixture_set["project"]
        actor = fixture_set["actor"]
        found = await run(session, permissions, actor, f"project = {project.key}")  # type: ignore[union-attr,arg-type]
        assert len(found) == 4

    async def test_priority_range(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        actor = fixture_set["actor"]
        assert await run(session, permissions, actor, "priority <= 2") == {  # type: ignore[arg-type]
            "로그인 실패",
            "완료 예정",
        }

    async def test_assignee_current_user(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        actor = fixture_set["actor"]
        assert await run(session, permissions, actor, "assignee = currentUser()") == {  # type: ignore[arg-type]
            "로그인 실패"
        }

    async def test_assignee_is_empty(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        actor = fixture_set["actor"]
        assert await run(session, permissions, actor, "assignee IS EMPTY") == {  # type: ignore[arg-type]
            "담당자 없음",
            "완료 예정",
        }

    async def test_labels_membership(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        actor = fixture_set["actor"]
        assert await run(session, permissions, actor, 'labels = "urgent"') == {  # type: ignore[arg-type]
            "로그인 실패",
            "완료 예정",
        }

    async def test_labels_contains(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        actor = fixture_set["actor"]
        assert await run(session, permissions, actor, 'labels ~ "urg"') == {  # type: ignore[arg-type]
            "로그인 실패",
            "완료 예정",
        }

    async def test_summary_contains_korean(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        actor = fixture_set["actor"]
        assert await run(session, permissions, actor, 'summary ~ "검색"') == {"느린 검색"}  # type: ignore[arg-type]

    async def test_status_and_category(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        actor = fixture_set["actor"]
        assert len(await run(session, permissions, actor, 'status = "Open"')) == 4  # type: ignore[arg-type]
        assert len(await run(session, permissions, actor, "statusCategory = todo")) == 4  # type: ignore[arg-type]
        assert await run(session, permissions, actor, "statusCategory = done") == set()  # type: ignore[arg-type]

    async def test_and_or_not_combination(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        actor = fixture_set["actor"]
        found = await run(
            session,
            permissions,
            actor,
            'labels = "urgent" AND NOT priority = 1',  # type: ignore[arg-type]
        )
        assert found == {"완료 예정"}

    async def test_in_list(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        actor = fixture_set["actor"]
        assert await run(session, permissions, actor, "priority IN (1, 5)") == {  # type: ignore[arg-type]
            "로그인 실패",
            "담당자 없음",
        }

    async def test_date_function_boundary(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        actor = fixture_set["actor"]
        soon = await run(session, permissions, actor, "due <= endOfWeek()")  # type: ignore[arg-type]
        assert "로그인 실패" in soon
        assert "느린 검색" not in soon  # 30일 뒤

    async def test_custom_field_equality(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        actor = fixture_set["actor"]
        assert await run(session, permissions, actor, 'cf["severity"] = high') == {  # type: ignore[arg-type]
            "로그인 실패"
        }

    async def test_custom_field_emptiness(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        actor = fixture_set["actor"]
        assert await run(session, permissions, actor, 'cf["severity"] IS EMPTY') == {  # type: ignore[arg-type]
            "담당자 없음",
            "완료 예정",
        }

    async def test_order_by_changes_first_row(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        actor = fixture_set["actor"]
        service = SearchService(session, permissions)
        asc = await service.search(actor, "ORDER BY priority ASC", PageRequest(limit=50))  # type: ignore[arg-type]
        desc = await service.search(
            actor,
            "ORDER BY priority DESC",
            PageRequest(limit=50),  # type: ignore[arg-type]
        )
        assert asc.items[0].priority == 1
        assert desc.items[0].priority == 5


@pytest.mark.integration
class TestAclEnforcement:
    async def test_results_are_scoped_to_visible_projects(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        """권한 없는 프로젝트의 이슈는 어떤 질의로도 나오면 안 된다."""
        hidden = Project(key=f"H{secrets.token_hex(3).upper()}", name="Hidden")
        session.add(hidden)
        await session.flush()

        insider = User(email=f"h-{new_id()}@e.com", display_name="H", status="active")
        session.add(insider)
        await session.flush()
        repo = RoleRepository(session)
        role = Role(name=f"h-{secrets.token_hex(4)}", scope_kind="project")
        repo.add(role)
        await session.flush()
        for permission in (perms.ISSUE_VIEW, perms.ISSUE_CREATE):
            repo.grant(role.id, permission)
        repo.assign(
            role_id=role.id,
            scope=Scope.project(hidden.id),
            principal_kind="user",
            principal_id=insider.id,
        )
        await session.flush()

        insider_actor = Actor(
            user_id=insider.id,
            email=insider.email,
            is_active=True,
            mfa_satisfied_at=utcnow(),
        )
        await IssueService(session, permissions).create(
            insider_actor,
            NewIssue(
                project_id=hidden.id,
                type_id=fixture_set["type"].id,  # type: ignore[union-attr]
                summary="기밀",
            ),
        )
        await session.flush()

        # 조건 없는 질의로도, 명시적으로 지목해도 보이지 않는다.
        actor = fixture_set["actor"]
        assert "기밀" not in await run(session, permissions, actor, "")  # type: ignore[arg-type]
        assert "기밀" not in await run(
            session,
            permissions,
            actor,
            f"project = {hidden.key}",  # type: ignore[arg-type]
        )

    async def test_no_permissions_sees_nothing(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        stranger = User(email=f"n-{new_id()}@e.com", display_name="N", status="active")
        session.add(stranger)
        await session.flush()
        actor = Actor(
            user_id=stranger.id,
            email=stranger.email,
            is_active=True,
            mfa_satisfied_at=utcnow(),
        )
        assert await run(session, permissions, actor, "") == set()


@pytest.mark.integration
class TestSecurityLevelIsAlsoAFilter:
    """객체 수준 제한이 **검색·내보내기·보드로 통째로 샜다.**

    단건 조회는 관문(`SecurityLevelGuard`)에 막히는데, 그 관문은 `subject=` 를
    준 호출에서만 돈다. IQL 검색·저장 필터·CSV 내보내기·보드·간트·캘린더·
    리포트·데스크 큐는 subject 가 없어서 전부 지나쳤다. 같은 모듈의 검색
    색인은 `restricted_to` 로 이미 막고 있었는데 SQL 경로만 빠져 있었다.
    """

    async def _restrict(
        self, session: AsyncSession, fixture_set: dict[str, object], grantee_id: UUID | None
    ) -> None:
        project = fixture_set["project"]
        level = SecurityLevel(
            project_id=project.id,  # type: ignore[union-attr]
            name=f"Restricted-{secrets.token_hex(3)}",
            grantees=[] if grantee_id is None else [{"kind": "user", "id": str(grantee_id)}],
        )
        session.add(level)
        await session.flush()
        issues = cast(dict[str, object], fixture_set["issues"])
        issues["a"].issue.security_level_id = level.id  # type: ignore[union-attr]
        await session.flush()

    async def test_restricted_issue_drops_out_of_search(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        other = fixture_set["other"]
        await self._restrict(session, fixture_set, other.id)  # type: ignore[union-attr]

        actor = fixture_set["actor"]  # owner — 허용 목록에 없다
        found = await run(session, permissions, actor, "")  # type: ignore[arg-type]
        assert "로그인 실패" not in found
        assert "느린 검색" in found  # 나머지는 그대로 나온다

    async def test_the_grantee_still_finds_it(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        owner = fixture_set["owner"]
        await self._restrict(session, fixture_set, owner.id)  # type: ignore[union-attr]

        actor = fixture_set["actor"]
        assert "로그인 실패" in await run(session, permissions, actor, "")  # type: ignore[arg-type]

    async def test_a_level_with_nobody_on_it_hides_from_everyone(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        """관문이 내리는 것과 같은 답이다 — 빈 허용 목록은 아무도 아니다."""
        await self._restrict(session, fixture_set, None)
        actor = fixture_set["actor"]
        assert "로그인 실패" not in await run(session, permissions, actor, "")  # type: ignore[arg-type]


@pytest.mark.integration
class TestPagingKeepsEveryRow:
    async def test_an_order_by_query_yields_each_issue_exactly_once(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        """**2페이지부터 행이 조용히 사라졌다.**

        커서가 `WHERE id > X` 인데 정렬은 IQL 이 정했다. 1페이지 마지막 행의
        id 는 정렬 안에서 아무 자리도 아니어서, 다음 페이지가 아직 안 보여 준
        행 중 id 가 그보다 작은 것을 통째로 버리고 이미 보여 준 행 중 id 가
        큰 것을 다시 실었다. 상담원은 큐를 끝까지 넘겨도 자기 티켓의 절반을
        영영 못 봤다.
        """
        project = fixture_set["project"]
        service = SearchService(session, permissions)
        actor = fixture_set["actor"]
        iql = f"project = {project.key} ORDER BY priority ASC"  # type: ignore[union-attr]

        seen: list[str] = []
        cursor: str | None = None
        for _ in range(10):  # 무한 루프 방지
            page = await service.search(
                actor,  # type: ignore[arg-type]
                iql,
                PageRequest(limit=2, cursor=cursor),
            )
            seen.extend(row.summary for row in page.items)
            cursor = page.next_cursor
            if cursor is None:
                break

        assert cursor is None, "페이지가 끝나지 않았다"
        assert sorted(seen) == sorted(["로그인 실패", "느린 검색", "담당자 없음", "완료 예정"])
        assert len(seen) == len(set(seen)), f"같은 이슈가 두 번 나왔다: {seen}"
        # 정렬도 지켜진다 — priority 1, 2, 3, 5.
        assert seen == ["로그인 실패", "완료 예정", "느린 검색", "담당자 없음"]


@pytest.mark.integration
class TestSavedFilters:
    async def test_create_and_run(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        actor = fixture_set["actor"]
        service = SavedFilterService(session, permissions)
        saved = await service.create(actor, name="내 이슈", iql="assignee = currentUser()")  # type: ignore[arg-type]
        page = await service.run(actor, saved.id, PageRequest(limit=50))  # type: ignore[arg-type]
        assert {i.summary for i in page.items} == {"로그인 실패"}

    async def test_invalid_iql_rejected_at_save(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        """깨진 필터를 저장하면 나중에 실행할 때 터진다."""
        actor = fixture_set["actor"]
        with pytest.raises(iql_errors.IQLError):
            await SavedFilterService(session, permissions).create(
                actor,
                name="깨짐",
                iql="project = ",  # type: ignore[arg-type]
            )

    async def test_runs_with_runner_permissions_not_owners(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        """공유 필터가 소유자 권한을 승계하면 공유가 곧 권한 상승이 된다."""
        owner_actor = fixture_set["actor"]
        service = SavedFilterService(session, permissions)
        shared = await service.create(
            owner_actor,
            name="전체",
            iql="",
            is_shared=True,  # type: ignore[arg-type]
        )

        stranger = User(email=f"s-{new_id()}@e.com", display_name="S", status="active")
        session.add(stranger)
        await session.flush()
        stranger_actor = Actor(
            user_id=stranger.id,
            email=stranger.email,
            is_active=True,
            mfa_satisfied_at=utcnow(),
        )
        page = await service.run(stranger_actor, shared.id, PageRequest(limit=50))
        assert page.items == []  # 실행자에게 권한이 없으므로 빈 결과

    async def test_private_filter_hidden_from_others(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        from ieum.core.exceptions import NotFoundError

        owner_actor = fixture_set["actor"]
        service = SavedFilterService(session, permissions)
        private = await service.create(owner_actor, name="비공개", iql="priority = 1")  # type: ignore[arg-type]

        other = fixture_set["other"]
        other_actor = Actor(
            user_id=other.id,  # type: ignore[union-attr]
            email=other.email,  # type: ignore[union-attr]
            is_active=True,
            mfa_satisfied_at=utcnow(),
        )
        # 존재 자체를 숨긴다. 남의 필터 이름을 열거할 수 있으면 안 된다.
        with pytest.raises(NotFoundError):
            await service.get(other_actor, private.id)

    async def test_duplicate_name_rejected(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        from ieum.core.exceptions import ConflictError

        actor = fixture_set["actor"]
        service = SavedFilterService(session, permissions)
        await service.create(actor, name="같은 이름", iql="priority = 1")  # type: ignore[arg-type]
        with pytest.raises(ConflictError):
            await service.create(actor, name="같은 이름", iql="priority = 2")  # type: ignore[arg-type]

    async def test_update_keeps_id(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        """질의를 다듬어도 id 는 그대로다 — 지우고 다시 만들면 링크가 끊긴다."""
        actor = fixture_set["actor"]
        service = SavedFilterService(session, permissions)
        saved = await service.create(actor, name="다듬기 전", iql="priority = 1")  # type: ignore[arg-type]
        updated = await service.update(
            actor,  # type: ignore[arg-type]
            saved.id,
            name="다듬은 뒤",
            iql="priority = 2",
            is_shared=True,
        )
        assert updated.id == saved.id
        assert (updated.name, updated.iql, updated.is_shared) == ("다듬은 뒤", "priority = 2", True)

    async def test_update_rejects_broken_iql(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        actor = fixture_set["actor"]
        service = SavedFilterService(session, permissions)
        saved = await service.create(actor, name="멀쩡", iql="priority = 1")  # type: ignore[arg-type]
        with pytest.raises(iql_errors.IQLError):
            await service.update(actor, saved.id, iql="project = ")  # type: ignore[arg-type]

    async def test_update_rejects_duplicate_name(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        from ieum.core.exceptions import ConflictError

        actor = fixture_set["actor"]
        service = SavedFilterService(session, permissions)
        await service.create(actor, name="첫째", iql="priority = 1")  # type: ignore[arg-type]
        second = await service.create(actor, name="둘째", iql="priority = 2")  # type: ignore[arg-type]
        with pytest.raises(ConflictError):
            await service.update(actor, second.id, name="첫째")  # type: ignore[arg-type]

    async def test_same_name_on_self_is_not_a_conflict(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        """이름은 그대로 두고 질의만 고치는 게 제일 흔한 수정이다."""
        actor = fixture_set["actor"]
        service = SavedFilterService(session, permissions)
        saved = await service.create(actor, name="그대로", iql="priority = 1")  # type: ignore[arg-type]
        updated = await service.update(actor, saved.id, name="그대로", iql="priority = 3")  # type: ignore[arg-type]
        assert updated.iql == "priority = 3"

    async def test_cannot_update_shared_filter_of_another_user(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        """공유는 읽기다. 남의 필터를 고칠 수 있으면 공유가 곧 편집 권한이 된다."""
        from ieum.core.exceptions import PermissionDeniedError

        owner_actor = fixture_set["actor"]
        service = SavedFilterService(session, permissions)
        shared = await service.create(
            owner_actor,
            name="공유 필터",
            iql="priority = 1",
            is_shared=True,  # type: ignore[arg-type]
        )

        other = fixture_set["other"]
        other_actor = Actor(
            user_id=other.id,  # type: ignore[union-attr]
            email=other.email,  # type: ignore[union-attr]
            is_active=True,
            mfa_satisfied_at=utcnow(),
        )
        with pytest.raises(PermissionDeniedError):
            await service.update(other_actor, shared.id, iql="priority = 5")


@pytest.mark.integration
class TestValidateApi:
    async def test_valid_query_reports_fields(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        actor = fixture_set["actor"]
        result = await SearchService(session, permissions).validate(
            actor,
            "assignee = currentUser() ORDER BY priority DESC",  # type: ignore[arg-type]
        )
        assert result.valid
        assert set(result.fields or []) == {"assignee", "priority"}

    async def test_invalid_query_reports_position(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        """타이핑 중 호출되므로 예외가 아니라 결과로 돌려준다."""
        actor = fixture_set["actor"]
        result = await SearchService(session, permissions).validate(actor, "assigne = x")  # type: ignore[arg-type]
        assert not result.valid
        assert result.error is not None
        assert result.error["code"] == "iql.unknown_field"
        assert "offset" in result.error


class TestFilterChipShapes:
    """프론트 필터 칩이 만들어 내는 질의 모양.

    칩 → IQL 변환은 웹에 있고 문법은 여기 있다. 둘이 갈라지면 사용자는
    필터를 켜는 순간 422 를 본다. 그 조합을 여기서 고정한다
    (apps/web/src/features/issues/iql.ts 와 짝).
    """

    @pytest.mark.parametrize(
        "iql",
        [
            'project = "ENG"',
            'statusCategory = "todo"',
            'statusCategory IN ("todo", "done")',
            'type = "Task"',
            'type IN ("Task", "Bug")',
            "priority = 1",
            "priority IN (1, 2)",
            "assignee = currentUser()",
            "assignee IS EMPTY",
            'assignee = "01a07619-e13a-751c-96f4-079a061f393f"',
            'summary ~ "login"',
            'project = "ENG" AND statusCategory = "in_progress"'
            ' AND assignee = currentUser() AND summary ~ "login"',
        ],
    )
    def test_chip_query_compiles(self, iql: str) -> None:
        from ieum.modules.issues.iql.compiler import compile_query

        compile_query(
            parse(iql),
            acl=Acl(permission=perms.ISSUE_VIEW, is_global=True),
            ctx=FunctionContext(actor_id=new_id()),
            project_ids={"ENG": new_id()},
        )


@pytest.mark.integration
class TestSuggest:
    """자동완성의 값 제안. 자리 판단은 test_iql_suggest.py 가 본다.

    값은 권한을 탄다 — 못 보는 프로젝트의 키가 목록에 뜨면 그 자체가
    정보 누출이다 (auth.md 5절).
    """

    async def ask(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        actor: Actor,
        iql: str,
        offset: int | None = None,
    ) -> list[Suggestion]:
        result = await SearchService(session, permissions).suggest(
            actor, iql, len(iql) if offset is None else offset
        )
        return result.items

    async def test_project_values_come_from_the_catalog(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        actor = cast("Actor", fixture_set["actor"])
        project = cast("Project", fixture_set["project"])
        items = await self.ask(session, permissions, actor, 'project = "')
        assert project.key in [i.label for i in items]
        # 이름은 옆에 붙여 준다 — 키만으로는 어느 프로젝트인지 모른다.
        assert [i.detail for i in items if i.label == project.key] == ["Query Test"]

    async def test_invisible_projects_are_not_listed(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        hidden = Project(key=f"H{secrets.token_hex(3).upper()}", name="Hidden")
        session.add(hidden)
        await session.flush()

        actor = cast("Actor", fixture_set["actor"])
        items = await self.ask(session, permissions, actor, "project = ")
        assert hidden.key not in [i.label for i in items]

    async def test_status_values_come_from_the_workflow(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        actor = cast("Actor", fixture_set["actor"])
        items = await self.ask(session, permissions, actor, "status = ")
        assert "Open" in [i.label for i in items]

    async def test_type_values_come_from_the_project(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        actor = cast("Actor", fixture_set["actor"])
        issue_type = cast("IssueType", fixture_set["type"])
        items = await self.ask(session, permissions, actor, "type = ")
        assert issue_type.name in [i.label for i in items]

    async def test_types_of_invisible_projects_are_not_listed(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        """유형 이름은 그냥 이름이 아니다 ("Security Incident")."""
        hidden_project = Project(key=f"S{secrets.token_hex(3).upper()}", name="Secret")
        session.add(hidden_project)
        await session.flush()
        visible_type = cast("IssueType", fixture_set["type"])
        hidden_type = IssueType(
            project_id=hidden_project.id,
            name=f"Secret-{secrets.token_hex(3)}",
            workflow_id=visible_type.workflow_id,
        )
        session.add(hidden_type)
        await session.flush()

        actor = cast("Actor", fixture_set["actor"])
        found = [i.label for i in await self.ask(session, permissions, actor, "type = ")]
        assert hidden_type.name not in found
        # 전역 유형(프로젝트 없음)은 그대로 보인다.
        assert visible_type.name in found

    async def test_label_values_come_from_visible_issues(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        actor = cast("Actor", fixture_set["actor"])
        items = await self.ask(session, permissions, actor, "labels = ")
        assert {"urgent", "auth", "perf"} <= {i.label for i in items}

    async def test_label_prefix_narrows(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        actor = cast("Actor", fixture_set["actor"])
        items = await self.ask(session, permissions, actor, 'labels = "ur')
        assert [i.label for i in items] == ["urgent"]

    async def test_labels_of_issues_i_cannot_see_are_not_suggested(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        """**라벨도 이슈의 내용이다.** 보안 레벨이 걸린 이슈의 라벨이 자동완성에
        뜨면, 검색 결과가 막은 것을 제안 목록이 연다. 휴지통 이슈의 라벨은
        0건짜리 질의를 권하는 셈이라 함께 뺀다."""
        actor = cast("Actor", fixture_set["actor"])
        project = cast("Project", fixture_set["project"])
        issue_type = cast("IssueType", fixture_set["type"])
        service = IssueService(session, permissions)
        sealed = await service.create(
            actor,
            NewIssue(
                project_id=project.id,
                type_id=issue_type.id,
                summary="인수 건",
                labels=["acquisition-talks"],
            ),
        )
        trashed = await service.create(
            actor,
            NewIssue(
                project_id=project.id,
                type_id=issue_type.id,
                summary="버린 것",
                labels=["abandoned-plan"],
            ),
        )
        insider = User(email=f"i-{new_id()}@e.com", display_name="I", status="active")
        session.add(insider)
        await session.flush()
        level = SecurityLevel(
            project_id=project.id,
            name=f"Board-{secrets.token_hex(3)}",
            grantees=[{"kind": "user", "id": str(insider.id)}],
        )
        session.add(level)
        await session.flush()
        sealed.issue.security_level_id = level.id
        trashed.issue.archived_at = utcnow()
        await session.flush()

        found = {i.label for i in await self.ask(session, permissions, actor, "labels = ")}
        assert "acquisition-talks" not in found, "못 보는 이슈의 라벨이 제안됐다"
        assert "abandoned-plan" not in found, "휴지통 이슈의 라벨이 제안됐다"
        # 보이는 이슈의 라벨은 그대로다.
        assert {"urgent", "auth", "perf"} <= found

    async def test_user_values_show_the_name_but_insert_the_id(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        """사용자 값은 UUID 로 컴파일된다. 손으로 칠 수 있는 값이 아니다."""
        actor = cast("Actor", fixture_set["actor"])
        owner = cast("User", fixture_set["owner"])
        items = await self.ask(session, permissions, actor, "assignee = Own")
        picked = next(i for i in items if i.label == "Owner")
        assert picked.insert == f'"{owner.id}" '
        assert picked.detail == owner.email

    async def test_picked_value_compiles(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        """제안을 그대로 끼운 질의는 반드시 실행된다.

        고르는 순간 오류가 나는 제안은 없는 것만 못하다.
        """
        actor = cast("Actor", fixture_set["actor"])
        service = SearchService(session, permissions)
        heads = (
            "project = ",
            "status = ",
            "labels = ",
            "assignee = ",
            "priority = ",
            "archived = ",
            "created > ",
        )
        for head in heads:
            result = await service.suggest(actor, head, len(head))
            assert result.items, head
            for item in result.items[:3]:
                candidate = head[: result.start] + item.insert
                validation = await service.validate(actor, candidate)
                assert validation.valid, f"{candidate!r}: {validation.error}"

    async def test_custom_field_is_offered_and_its_options_too(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        actor = cast("Actor", fixture_set["actor"])
        fields = await self.ask(session, permissions, actor, "cf")
        assert 'cf["severity"]' in [i.label for i in fields]

        # 다중 선택도 고를 값이 있다. 종류 이름을 잘못 적어 두어 비어 있었다.
        session.add(
            FieldDefinition(
                key="area", name="영역", kind="multi_select", config={"options": ["web", "api"]}
            )
        )
        await session.flush()
        areas = await self.ask(session, permissions, actor, 'cf["area"] = ')
        assert {i.label for i in areas} >= {"web", "api"}

        values = await self.ask(session, permissions, actor, 'cf["severity"] = ')
        assert {"low", "high"} == {i.label for i in values}

    async def test_broken_query_gives_an_empty_list_not_an_error(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        actor = cast("Actor", fixture_set["actor"])
        result = await SearchService(session, permissions).suggest(actor, "project = = =", 13)
        assert result.items == []
        assert result.length == 0

    async def test_list_position_offers_values_inside_the_parenthesis(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        actor = cast("Actor", fixture_set["actor"])
        assert [i.label for i in await self.ask(session, permissions, actor, "labels IN ")] == ["("]
        inside = await self.ask(session, permissions, actor, "labels IN (")
        assert "urgent" in [i.label for i in inside]


class TestRefusedBeforeItRuns:
    """문법은 맞지만 뜻이 없는 질의. **400 이어야지 500 이면 안 된다.**"""

    @pytest.mark.parametrize(
        "text",
        [
            'created >= startOfDay("x")',
            "created >= startOfDay(true)",
            "created >= startOfDay(99999999)",
            'cf["due_on"] = startOfDay()',
            "summary = now()",
            "key = abc",
            "key = true",
            "status IN ((a, b), c)",
        ],
    )
    def test_it_is_an_iql_error(self, text: str) -> None:
        with pytest.raises(iql_errors.IQLError):
            compile_only(text)

    def test_a_day_before_time_begins_is_refused(self) -> None:
        """서울의 1년 1월 1일 0시는 UTC 로 0년이다. 담을 수 없는 값이다."""
        from ieum.modules.issues.iql.compiler import compile_query

        with pytest.raises(iql_errors.IQLError):
            compile_query(
                parse('created >= "0001-01-01"'),
                acl=Acl(permission=perms.ISSUE_VIEW, is_global=True),
                ctx=FunctionContext(actor_id=new_id(), timezone="Asia/Seoul"),
            )

    def test_a_nul_character_is_refused(self) -> None:
        with pytest.raises(iql_errors.IQLError) as exc:
            parse('summary = "a\x00b"')
        assert exc.value.code == "iql.syntax_error"


@pytest.mark.integration
class TestValuesOfEveryShape:
    """값의 모양이 달라도 답이 나온다. 전에는 드라이버까지 내려가 500 이었다."""

    @pytest.mark.parametrize(
        ("iql", "expected"),
        [
            ("status = 5", set()),
            ("labels = 5", set()),
            ("summary ~ 3", set()),
            ("priority = 99999999999", set()),
            ("priority <= 1.5", {"로그인 실패"}),
            ("priority = 1.0", {"로그인 실패"}),
            ('key = "%s-1"', {"로그인 실패"}),
            ("key = 1", {"로그인 실패"}),
            ("key = 99999999999", set()),
            ('key IN ("%s-1", 2)', {"로그인 실패", "느린 검색"}),
            ('key != "%s-1"', {"느린 검색", "담당자 없음", "완료 예정"}),
            ('parent = "%s-1"', set()),
        ],
    )
    async def test_it_answers(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
        iql: str,
        expected: set[str],
    ) -> None:
        actor = cast(Actor, fixture_set["actor"])
        key = cast(Project, fixture_set["project"]).key
        iql = iql.replace("%s", key)
        assert await run(session, permissions, actor, iql) == expected

    async def test_a_custom_user_field_takes_current_user(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        actor = cast(Actor, fixture_set["actor"])
        definition = FieldDefinition(key="reviewer", name="검토자", kind="user", config={})
        session.add(definition)
        await session.flush()
        issues = cast(dict[str, Any], fixture_set["issues"])
        session.add(
            IssueFieldValue(
                issue_id=issues["a"].issue.id, field_key=definition.key, value=str(actor.user_id)
            )
        )
        await session.flush()
        assert await run(session, permissions, actor, 'cf["reviewer"] = currentUser()') == {
            "로그인 실패"
        }

    async def test_equals_looks_inside_a_multi_select(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        """배열과 글자를 `=` 로 견주면 절대 안 맞는다. 라벨처럼 "골랐나" 를 묻는다."""
        actor = cast(Actor, fixture_set["actor"])
        definition = FieldDefinition(
            key="area", name="영역", kind="multi_select", config={"options": ["화면", "서버"]}
        )
        session.add(definition)
        await session.flush()
        issues = cast(dict[str, Any], fixture_set["issues"])
        session.add(
            IssueFieldValue(
                issue_id=issues["a"].issue.id, field_key=definition.key, value=["화면", "서버"]
            )
        )
        await session.flush()
        assert await run(session, permissions, actor, 'cf["area"] = "서버"') == {"로그인 실패"}
        assert await run(session, permissions, actor, 'cf["area"] IN ("서버")') == {"로그인 실패"}
        assert "로그인 실패" not in await run(session, permissions, actor, 'cf["area"] != "서버"')

    async def test_like_wildcards_are_letters(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        actor = cast(Actor, fixture_set["actor"])
        issues = cast(dict[str, Any], fixture_set["issues"])
        issues["a"].issue.summary = "100% 실패_a"
        await session.flush()
        assert await run(session, permissions, actor, 'summary ~ "%"') == {"100% 실패_a"}
        assert await run(session, permissions, actor, 'summary ~ "_"') == {"100% 실패_a"}
        assert await run(session, permissions, actor, 'labels ~ "%"') == set()

    async def test_sorting_by_parent_keeps_issues_without_one(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        actor = cast(Actor, fixture_set["actor"])
        assert len(await run(session, permissions, actor, "ORDER BY parent")) == 4


@pytest.mark.integration
class TestNegationKeepsTheEmptyOnes:
    """`!=` 는 "그게 아닌 것 전부" 다. 값이 없는 것이 제일 먼저 나와야 한다."""

    @pytest.mark.parametrize("operator", ["assignee != {id}", "assignee NOT IN ({id})"])
    async def test_unassigned_is_not_that_person(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
        operator: str,
    ) -> None:
        actor = cast(Actor, fixture_set["actor"])
        iql = operator.format(id="currentUser()")
        assert await run(session, permissions, actor, iql) == {
            "느린 검색",
            "담당자 없음",
            "완료 예정",
        }

    async def test_not_a_condition_is_everything_else(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        """조건과 그 부정을 합치면 전부여야 한다. 마감 없는 것이 양쪽에서 빠졌다."""
        actor = cast(Actor, fixture_set["actor"])
        yes = await run(session, permissions, actor, "due <= endOfDay()")
        no = await run(session, permissions, actor, "NOT due <= endOfDay()")
        assert len(yes) + len(no) == 4


@pytest.mark.integration
class TestTheBinIsOutOfTheWay:
    async def test_archived_shows_up_only_when_asked_for(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        actor = cast(Actor, fixture_set["actor"])
        issues = cast(dict[str, Any], fixture_set["issues"])
        issues["a"].issue.archived_at = utcnow()
        await session.flush()
        live = {"느린 검색", "담당자 없음", "완료 예정"}
        assert await run(session, permissions, actor, "") == live
        assert await run(session, permissions, actor, "archived = true") == {"로그인 실패"}
        assert await run(session, permissions, actor, "archived = false") == live
        assert await run(session, permissions, actor, "archived != true") == live
        assert await run(session, permissions, actor, "archived != false") == {"로그인 실패"}


@pytest.mark.integration
class TestDaysAreTheReadersDays:
    """`startOfDay()` 는 **부르는 사람의** 하루다. 서버의 UTC 하루가 아니다."""

    def _in(self, fixture_set: dict[str, object], zone: str) -> Actor:
        return replace(cast(Actor, fixture_set["actor"]), timezone=zone)

    def _freeze(self, monkeypatch: pytest.MonkeyPatch, now: datetime) -> None:
        monkeypatch.setattr(
            SearchService,
            "_context",
            lambda _self, actor: FunctionContext(
                actor_id=actor.user_id, timezone=actor.timezone, now=now
            ),
        )

    async def test_seoul_morning_is_today_not_yesterday(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # 서울은 5일 08:00, UTC 는 아직 4일 23:00 이다.
        self._freeze(monkeypatch, datetime(2026, 3, 4, 23, tzinfo=UTC))
        issues = cast(dict[str, Any], fixture_set["issues"])
        issues["a"].issue.created_at = datetime(2026, 3, 4, 14, tzinfo=UTC)  # 서울 4일 23시
        issues["b"].issue.created_at = datetime(2026, 3, 4, 16, tzinfo=UTC)  # 서울 5일 01시
        for name in ("c", "d"):
            issues[name].issue.created_at = datetime(2026, 1, 1, tzinfo=UTC)
        await session.flush()

        seoul = self._in(fixture_set, "Asia/Seoul")
        assert await run(session, permissions, seoul, "created >= startOfDay()") == {"느린 검색"}
        assert await run(session, permissions, seoul, "created >= 2026-03-05") == {"느린 검색"}
        utc = self._in(fixture_set, "Not/AZone")
        assert await run(session, permissions, utc, "created >= startOfDay()") == {
            "로그인 실패",
            "느린 검색",
        }

    async def test_a_deadline_today_is_not_before_today(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """마감일은 시간대가 없는 날이다. 뉴욕에서도 오늘 마감은 오늘이다."""
        self._freeze(monkeypatch, datetime(2026, 3, 4, 17, tzinfo=UTC))
        issues = cast(dict[str, Any], fixture_set["issues"])
        issues["a"].issue.due_date = date(2026, 3, 4)
        issues["b"].issue.due_date = date(2026, 3, 3)
        await session.flush()
        for zone in ("America/New_York", "Asia/Seoul", "UTC"):
            actor = self._in(fixture_set, zone)
            today = "2026-03-05" if zone == "Asia/Seoul" else "2026-03-04"
            late = await run(session, permissions, actor, "due < startOfDay()")
            assert late == await run(session, permissions, actor, f"due < {today}"), zone


@pytest.mark.integration
class TestSavingAFilterThatCannotRun:
    async def test_an_unknown_field_is_refused_when_saved(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        fixture_set: dict[str, object],
    ) -> None:
        actor = cast(Actor, fixture_set["actor"])
        with pytest.raises(iql_errors.IQLError):
            await SavedFilterService(session, permissions).create(
                actor, name="깨진 필터", iql="assigne = 1"
            )
