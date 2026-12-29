"""issues·boards 통합 테스트. 라우터 배선과 경로 우선순위를 고정한다."""

from __future__ import annotations

import asyncio
import secrets
from typing import Any

import httpx
import pytest

pytestmark = pytest.mark.integration

BASE = "/api/v1"
ADMIN_EMAIL = "admin@example.com"
ADMIN_PASSWORD = "seed-admin-password-1234"


async def _auth(client: httpx.AsyncClient) -> dict[str, str]:
    r = await client.post(
        f"{BASE}/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}
    )
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def _project(client: httpx.AsyncClient, headers: dict[str, str]) -> dict[str, Any]:
    r = await client.post(
        f"{BASE}/projects",
        json={"key": "T" + secrets.token_hex(3).upper(), "name": "API Test"},
        headers=headers,
    )
    assert r.status_code == 201, r.text
    return dict(r.json())


class TestMetadataRoutes:
    """`/issues/types` 는 `/issues/{issue_id}` 보다 **먼저** 선언돼야 한다.

    뒤에 두면 FastAPI 가 "types" 를 issue_id 로 읽어 422 를 낸다. 이건 선언
    순서에만 달려 있어서 리팩터링 한 번에 조용히 깨진다.
    """

    async def test_types_not_shadowed_by_issue_id(self, app_client: httpx.AsyncClient) -> None:
        headers = await _auth(app_client)
        project = await _project(app_client, headers)
        r = await app_client.get(
            f"{BASE}/issues/types", params={"project_id": project["id"]}, headers=headers
        )
        assert r.status_code == 200, r.text
        assert [t["name"] for t in r.json()], "시드 유형이 보여야 한다"

    async def test_states_not_shadowed_by_issue_id(self, app_client: httpx.AsyncClient) -> None:
        headers = await _auth(app_client)
        project = await _project(app_client, headers)
        r = await app_client.get(
            f"{BASE}/issues/states", params={"project_id": project["id"]}, headers=headers
        )
        assert r.status_code == 200, r.text
        assert {s["category"] for s in r.json()} == {"todo", "in_progress", "done"}

    async def test_fields_not_shadowed_by_issue_id(self, app_client: httpx.AsyncClient) -> None:
        headers = await _auth(app_client)
        project = await _project(app_client, headers)
        types = (
            await app_client.get(
                f"{BASE}/issues/types", params={"project_id": project["id"]}, headers=headers
            )
        ).json()
        r = await app_client.get(
            f"{BASE}/issues/fields",
            params={"project_id": project["id"], "type_id": types[0]["id"]},
            headers=headers,
        )
        assert r.status_code == 200, r.text

    async def test_versions_not_shadowed_by_issue_id(self, app_client: httpx.AsyncClient) -> None:
        headers = await _auth(app_client)
        project = await _project(app_client, headers)
        r = await app_client.get(
            f"{BASE}/issues/versions", params={"project_id": project["id"]}, headers=headers
        )
        assert r.status_code == 200, r.text
        # 새 프로젝트에는 버전이 없다. 빈 목록이어야 하고 422 여선 안 된다.
        assert r.json() == []


class TestBoardRoutes:
    async def test_board_lifecycle(self, app_client: httpx.AsyncClient) -> None:
        headers = await _auth(app_client)
        project = await _project(app_client, headers)
        types = (
            await app_client.get(
                f"{BASE}/issues/types", params={"project_id": project["id"]}, headers=headers
            )
        ).json()

        issue = (
            await app_client.post(
                f"{BASE}/issues",
                json={
                    "project_id": project["id"],
                    "type_id": types[0]["id"],
                    "summary": "board card",
                },
                headers=headers,
            )
        ).json()

        created = await app_client.post(
            f"{BASE}/boards",
            json={
                "project_id": project["id"],
                "name": "Main",
                "columns": [
                    {"name": "To Do", "iql": "statusCategory = todo"},
                    {"name": "In Progress", "iql": "statusCategory = in_progress", "wip_limit": 1},
                ],
            },
            headers=headers,
        )
        assert created.status_code == 201, created.text
        board_id = created.json()["id"]

        content = await app_client.get(f"{BASE}/boards/{board_id}/content", headers=headers)
        assert content.status_code == 200, content.text
        lanes = content.json()["lanes"]
        # 스윔레인이 없으면 키가 빈 레인 하나만 온다.
        assert [lane["key"] for lane in lanes] == [""]
        columns = lanes[0]["columns"]
        assert [c["loaded"] for c in columns] == [1, 0]
        assert columns[0]["issues"][0]["key"] == issue["key"]

        transitions = (
            await app_client.get(f"{BASE}/issues/{issue['id']}/transitions", headers=headers)
        ).json()
        start = next(t for t in transitions if t["name"] == "Start progress")

        moved = await app_client.post(
            f"{BASE}/boards/{board_id}/move",
            json={"issue_id": issue["id"], "transition_id": start["id"]},
            headers={**headers, "If-Match": str(issue["version"])},
        )
        assert moved.status_code == 200, moved.text
        assert moved.json()["state_category"] == "in_progress"

        after = (await app_client.get(f"{BASE}/boards/{board_id}/content", headers=headers)).json()[
            "lanes"
        ][0]["columns"]
        assert [c["loaded"] for c in after] == [0, 1]

    async def test_move_with_stale_version_conflicts(self, app_client: httpx.AsyncClient) -> None:
        headers = await _auth(app_client)
        project = await _project(app_client, headers)
        types = (
            await app_client.get(
                f"{BASE}/issues/types", params={"project_id": project["id"]}, headers=headers
            )
        ).json()
        issue = (
            await app_client.post(
                f"{BASE}/issues",
                json={"project_id": project["id"], "type_id": types[0]["id"], "summary": "x"},
                headers=headers,
            )
        ).json()
        board_id = (
            await app_client.post(
                f"{BASE}/boards",
                json={
                    "project_id": project["id"],
                    "name": "Main",
                    "columns": [{"name": "All", "iql": ""}],
                },
                headers=headers,
            )
        ).json()["id"]
        transitions = (
            await app_client.get(f"{BASE}/issues/{issue['id']}/transitions", headers=headers)
        ).json()
        start = next(t for t in transitions if t["name"] == "Start progress")

        first = await app_client.post(
            f"{BASE}/boards/{board_id}/move",
            json={"issue_id": issue["id"], "transition_id": start["id"]},
            headers={**headers, "If-Match": str(issue["version"])},
        )
        assert first.status_code == 200, first.text

        stale = await app_client.post(
            f"{BASE}/boards/{board_id}/move",
            json={"issue_id": issue["id"], "transition_id": start["id"]},
            headers={**headers, "If-Match": str(issue["version"])},
        )
        assert stale.status_code == 409, stale.text
        assert stale.json()["error"]["code"] == "common.version_conflict"

    async def test_broken_column_iql_rejected_at_save(self, app_client: httpx.AsyncClient) -> None:
        headers = await _auth(app_client)
        project = await _project(app_client, headers)
        r = await app_client.post(
            f"{BASE}/boards",
            json={
                "project_id": project["id"],
                "name": "Broken",
                "columns": [{"name": "X", "iql": "status ==== y"}],
            },
            headers=headers,
        )
        assert r.status_code == 422, r.text
        assert r.json()["error"]["code"] == "iql.syntax_error"


class TestUserDirectory:
    """담당자 피커가 쓰는 목록. `ids` 로 아는 id 만 이름으로 바꿀 수 있어야 한다."""

    async def test_lists_and_filters_by_ids(self, app_client: httpx.AsyncClient) -> None:
        headers = await _auth(app_client)
        invited = await app_client.post(
            f"{BASE}/users/invite",
            json={"email": f"pick-{secrets.token_hex(4)}@example.com", "display_name": "Picker"},
            headers=headers,
        )
        assert invited.status_code == 201, invited.text
        target = invited.json()["id"]

        all_users = await app_client.get(f"{BASE}/users", headers=headers)
        assert all_users.status_code == 200, all_users.text
        assert target in {u["id"] for u in all_users.json()["items"]}

        only = await app_client.get(f"{BASE}/users", params={"ids": target}, headers=headers)
        assert only.status_code == 200, only.text
        assert [u["id"] for u in only.json()["items"]] == [target]

    async def test_search_by_name(self, app_client: httpx.AsyncClient) -> None:
        headers = await _auth(app_client)
        name = f"Needle{secrets.token_hex(3)}"
        await app_client.post(
            f"{BASE}/users/invite",
            json={"email": f"n-{secrets.token_hex(4)}@example.com", "display_name": name},
            headers=headers,
        )
        r = await app_client.get(f"{BASE}/users", params={"q": name}, headers=headers)
        assert r.status_code == 200, r.text
        assert [u["display_name"] for u in r.json()["items"]] == [name]

    async def test_rejects_malformed_ids(self, app_client: httpx.AsyncClient) -> None:
        headers = await _auth(app_client)
        r = await app_client.get(f"{BASE}/users", params={"ids": "not-a-uuid"}, headers=headers)
        assert r.status_code == 422, r.text


class TestListRowShape:
    """목록 응답은 화면이 필요한 걸 스스로 담고 있어야 한다.

    key 와 상태 이름을 클라이언트가 별도 목록으로 이어 붙이게 하면, 그
    목록에 없는 프로젝트의 이슈는 키도 상태도 못 그린다.
    """

    async def test_summary_carries_key_and_state(self, app_client: httpx.AsyncClient) -> None:
        headers = await _auth(app_client)
        project = await _project(app_client, headers)
        types = (
            await app_client.get(
                f"{BASE}/issues/types", params={"project_id": project["id"]}, headers=headers
            )
        ).json()
        created = (
            await app_client.post(
                f"{BASE}/issues",
                json={"project_id": project["id"], "type_id": types[0]["id"], "summary": "row"},
                headers=headers,
            )
        ).json()

        listed = await app_client.get(
            f"{BASE}/issues", params={"project_id": project["id"]}, headers=headers
        )
        assert listed.status_code == 200, listed.text
        row = next(i for i in listed.json()["items"] if i["id"] == created["id"])
        assert row["key"] == created["key"]
        assert row["state_name"] == created["state_name"]
        assert row["state_category"] == "todo"

    async def test_search_rows_match_list_rows(self, app_client: httpx.AsyncClient) -> None:
        headers = await _auth(app_client)
        project = await _project(app_client, headers)
        types = (
            await app_client.get(
                f"{BASE}/issues/types", params={"project_id": project["id"]}, headers=headers
            )
        ).json()
        await app_client.post(
            f"{BASE}/issues",
            json={"project_id": project["id"], "type_id": types[0]["id"], "summary": "searchable"},
            headers=headers,
        )

        listed = (
            await app_client.get(
                f"{BASE}/issues", params={"project_id": project["id"]}, headers=headers
            )
        ).json()["items"]
        found = (
            await app_client.post(
                f"{BASE}/search/issues",
                json={"iql": f'project = "{project["key"]}"'},
                headers=headers,
            )
        ).json()["items"]
        assert [i["key"] for i in found] == [i["key"] for i in listed]
        assert found[0].keys() == listed[0].keys()

    async def test_deeply_nested_iql_is_a_syntax_error_not_a_500(
        self, app_client: httpx.AsyncClient
    ) -> None:
        """괄호 200 겹은 길이 상한 안이다. 재귀가 터져 500 이 나면 사람은 무엇을
        고칠지 모른다 — 다른 문법 오류와 같은 응답이어야 한다."""
        headers = await _auth(app_client)
        response = await app_client.post(
            f"{BASE}/search/issues",
            json={"iql": "(" * 200 + "priority = 1" + ")" * 200},
            headers=headers,
        )
        broken = await app_client.post(
            f"{BASE}/search/issues", json={"iql": "priority = "}, headers=headers
        )
        assert response.status_code == broken.status_code, response.text
        assert response.json()["error"]["code"] == "iql.syntax_error"


class TestPatchShape:
    """PATCH 계약. 조용히 아무것도 안 하는 게 제일 나쁜 실패다."""

    async def _issue(self, client: httpx.AsyncClient, headers: dict[str, str]) -> dict[str, Any]:
        project = await _project(client, headers)
        types = (
            await client.get(
                f"{BASE}/issues/types", params={"project_id": project["id"]}, headers=headers
            )
        ).json()
        return dict(
            (
                await client.post(
                    f"{BASE}/issues",
                    json={
                        "project_id": project["id"],
                        "type_id": types[0]["id"],
                        "summary": "before",
                    },
                    headers=headers,
                )
            ).json()
        )

    async def test_rejects_fields_outside_changes(self, app_client: httpx.AsyncClient) -> None:
        """`{"summary": "x"}` 를 200 으로 삼키면 클라이언트는 안 바뀐 걸 모른다."""
        headers = await _auth(app_client)
        issue = await self._issue(app_client, headers)
        r = await app_client.patch(
            f"{BASE}/issues/{issue['id']}", json={"summary": "sneaky"}, headers=headers
        )
        assert r.status_code == 422, r.text

    async def test_applies_changes(self, app_client: httpx.AsyncClient) -> None:
        headers = await _auth(app_client)
        issue = await self._issue(app_client, headers)
        r = await app_client.patch(
            f"{BASE}/issues/{issue['id']}",
            json={"changes": {"summary": "after", "priority": 1}},
            headers=headers,
        )
        assert r.status_code == 200, r.text
        assert r.json()["summary"] == "after"
        assert r.json()["priority"] == 1

    async def test_null_clears_a_nullable_field(self, app_client: httpx.AsyncClient) -> None:
        headers = await _auth(app_client)
        issue = await self._issue(app_client, headers)
        me = (await app_client.get(f"{BASE}/auth/me", headers=headers)).json()

        assigned = await app_client.patch(
            f"{BASE}/issues/{issue['id']}",
            json={"changes": {"assignee_id": me["id"]}},
            headers=headers,
        )
        assert assigned.status_code == 200, assigned.text
        assert assigned.json()["assignee_id"] == me["id"]

        cleared = await app_client.patch(
            f"{BASE}/issues/{issue['id']}",
            json={"changes": {"assignee_id": None}},
            headers=headers,
        )
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["assignee_id"] is None

    async def test_uuid_arrives_as_a_string_and_is_coerced(
        self, app_client: httpx.AsyncClient
    ) -> None:
        """JSON 에는 UUID 타입이 없다. str 을 그대로 넣으면 같은 값을 다시
        보내도 '바뀐 것' 으로 기록되고 version 이 계속 올라간다."""
        headers = await _auth(app_client)
        issue = await self._issue(app_client, headers)
        me = (await app_client.get(f"{BASE}/auth/me", headers=headers)).json()

        first = await app_client.patch(
            f"{BASE}/issues/{issue['id']}",
            json={"changes": {"assignee_id": me["id"]}},
            headers=headers,
        )
        again = await app_client.patch(
            f"{BASE}/issues/{issue['id']}",
            json={"changes": {"assignee_id": me["id"]}},
            headers=headers,
        )
        assert again.json()["version"] == first.json()["version"], "같은 값 재전송은 no-op"

    async def test_rejects_a_malformed_uuid(self, app_client: httpx.AsyncClient) -> None:
        headers = await _auth(app_client)
        issue = await self._issue(app_client, headers)
        r = await app_client.patch(
            f"{BASE}/issues/{issue['id']}",
            json={"changes": {"assignee_id": "not-a-uuid"}},
            headers=headers,
        )
        assert r.status_code == 422, r.text
        assert r.json()["error"]["code"] == "issues.invalid_field_value"

    async def test_rejects_null_on_a_required_field(self, app_client: httpx.AsyncClient) -> None:
        headers = await _auth(app_client)
        issue = await self._issue(app_client, headers)
        r = await app_client.patch(
            f"{BASE}/issues/{issue['id']}", json={"changes": {"summary": None}}, headers=headers
        )
        assert r.status_code == 422, r.text

    async def test_rejects_bool_as_priority(self, app_client: httpx.AsyncClient) -> None:
        """bool 은 int 의 서브클래스다. True 가 우선순위 1 이 되면 안 된다."""
        headers = await _auth(app_client)
        issue = await self._issue(app_client, headers)
        r = await app_client.patch(
            f"{BASE}/issues/{issue['id']}", json={"changes": {"priority": True}}, headers=headers
        )
        assert r.status_code == 422, r.text

    async def test_accepts_an_iso_date_string(self, app_client: httpx.AsyncClient) -> None:
        headers = await _auth(app_client)
        issue = await self._issue(app_client, headers)
        r = await app_client.patch(
            f"{BASE}/issues/{issue['id']}",
            json={"changes": {"due_date": "2026-12-24"}},
            headers=headers,
        )
        assert r.status_code == 200, r.text
        assert r.json()["due_date"] == "2026-12-24"


class TestSprintRoutes:
    """스프린트 라우터 배선 (M5).

    `POST /sprints/issues` 는 지금은 형제 어느 것과도 겹치지 않는다(`{sprint_id}`
    를 쓰는 POST 는 모두 뒤에 조각이 하나 더 붙는다). 그래도 못 박아 두는 이유:
    누군가 `POST /sprints/{sprint_id}` 를 **이 줄 위에** 더하는 날 "issues" 가
    sprint_id 로 읽혀 422 가 된다. 선언 순서에만 달린 결함은 리팩터링 한 번에
    조용히 생긴다.
    """

    async def _setup(
        self, client: httpx.AsyncClient, headers: dict[str, str]
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        project = await _project(client, headers)
        types = (
            await client.get(
                f"{BASE}/issues/types", params={"project_id": project["id"]}, headers=headers
            )
        ).json()
        issue = (
            await client.post(
                f"{BASE}/issues",
                json={
                    "project_id": project["id"],
                    "type_id": types[0]["id"],
                    "summary": "sprint candidate",
                },
                headers=headers,
            )
        ).json()
        return dict(project), dict(issue)

    async def test_assign_route_takes_a_batch_and_the_issue_remembers(
        self, app_client: httpx.AsyncClient
    ) -> None:
        headers = await _auth(app_client)
        project, issue = await self._setup(app_client, headers)

        created = await app_client.post(
            f"{BASE}/sprints",
            json={"project_id": project["id"], "name": "Cycle 1", "goal": "ship it"},
            headers=headers,
        )
        assert created.status_code == 201, created.text
        sprint = created.json()
        assert sprint["state"] == "future"
        assert sprint["issues"] == 0

        moved = await app_client.post(
            f"{BASE}/sprints/issues",
            json={
                "project_id": project["id"],
                "sprint_id": sprint["id"],
                "issue_ids": [issue["id"]],
            },
            headers=headers,
        )
        assert moved.status_code == 200, moved.text
        assert moved.json() == {"moved": 1}

        # **이슈가 자기 스프린트를 말한다.** 화면이 "이 이슈는 이번 주기 일인가"
        # 를 이슈만 보고 답할 수 있어야 한다.
        again = (await app_client.get(f"{BASE}/issues/{issue['id']}", headers=headers)).json()
        assert again["sprint_id"] == sprint["id"]

        listed = (
            await app_client.get(
                f"{BASE}/sprints", params={"project_id": project["id"]}, headers=headers
            )
        ).json()
        assert [row["issues"] for row in listed] == [1]

    async def test_closing_without_a_disposition_is_refused(
        self, app_client: httpx.AsyncClient
    ) -> None:
        """**기본값을 두지 않는다.** 요청 단계에서 거절한다 — 조용히 백로그로
        흘려보내면 "다음에 하기로 했던 것" 이 아무도 안 보는 곳으로 간다."""
        headers = await _auth(app_client)
        project, _ = await self._setup(app_client, headers)
        sprint = (
            await app_client.post(
                f"{BASE}/sprints",
                json={"project_id": project["id"], "name": "Cycle 1"},
                headers=headers,
            )
        ).json()
        started = await app_client.post(f"{BASE}/sprints/{sprint['id']}/start", headers=headers)
        assert started.status_code == 200, started.text

        empty = await app_client.post(
            f"{BASE}/sprints/{sprint['id']}/close", json={}, headers=headers
        )
        assert empty.status_code == 422, empty.text

        both = await app_client.post(
            f"{BASE}/sprints/{sprint['id']}/close",
            json={"move_to": sprint["id"], "to_backlog": True},
            headers=headers,
        )
        assert both.status_code == 422, both.text

        ok = await app_client.post(
            f"{BASE}/sprints/{sprint['id']}/close",
            json={"to_backlog": True},
            headers=headers,
        )
        assert ok.status_code == 200, ok.text
        assert ok.json()["state"] == "closed"

    async def test_burndown_has_a_point_from_the_day_it_started(
        self, app_client: httpx.AsyncClient
    ) -> None:
        headers = await _auth(app_client)
        project, _ = await self._setup(app_client, headers)
        sprint = (
            await app_client.post(
                f"{BASE}/sprints",
                json={"project_id": project["id"], "name": "Cycle 1"},
                headers=headers,
            )
        ).json()

        # 시작 전에는 빈 목록이다. 되짚어 계산하지 않으므로 만들어 낼 값이 없다.
        before = await app_client.get(f"{BASE}/sprints/{sprint['id']}/burndown", headers=headers)
        assert before.status_code == 200
        assert before.json() == []

        await app_client.post(f"{BASE}/sprints/{sprint['id']}/start", headers=headers)
        after = (
            await app_client.get(f"{BASE}/sprints/{sprint['id']}/burndown", headers=headers)
        ).json()
        assert len(after) == 1
        assert set(after[0]) == {
            "on_date",
            "remaining_issues",
            "remaining_minutes",
            "total_issues",
            "total_minutes",
        }


async def _issue(
    client: httpx.AsyncClient, headers: dict[str, str], project: dict[str, Any], **over: Any
) -> dict[str, Any]:
    r = await client.post(
        f"{BASE}/issues",
        json={"project_id": project["id"], "summary": "일감", **over},
        headers=headers,
    )
    assert r.status_code == 201, r.text
    return dict(r.json())


class TestTwoPeopleAtOnce:
    """**요청 둘이 정말로 겹치는** 자리. 하나씩 부르면 전부 통과한다.

    한 번으로는 우연히 안 겹칠 수 있어 여러 번 돌린다.
    """

    ROUNDS = 8

    async def _patch(
        self, client: httpx.AsyncClient, headers: dict[str, str], issue_id: str, **changes: Any
    ) -> httpx.Response:
        return await client.patch(
            f"{BASE}/issues/{issue_id}", json={"changes": changes}, headers=headers
        )

    async def _get(
        self, client: httpx.AsyncClient, headers: dict[str, str], issue_id: str
    ) -> dict[str, Any]:
        return dict((await client.get(f"{BASE}/issues/{issue_id}", headers=headers)).json())

    async def test_one_version_accepts_one_edit(self, app_client: httpx.AsyncClient) -> None:
        """둘 다 200 이면 한 사람의 수정이 말없이 사라진 것이다."""
        headers = await _auth(app_client)
        project = await _project(app_client, headers)
        for _ in range(self.ROUNDS):
            issue = await _issue(app_client, headers, project)
            guarded = {**headers, "If-Match": str(issue["version"])}
            answers = await asyncio.gather(
                *[
                    self._patch(app_client, guarded, issue["id"], summary=text)
                    for text in ("하나", "둘")
                ]
            )
            assert sorted(r.status_code for r in answers) == [200, 409]

    async def test_two_moves_cannot_make_a_loop(self, app_client: httpx.AsyncClient) -> None:
        headers = await _auth(app_client)
        project = await _project(app_client, headers)
        for _ in range(self.ROUNDS):
            a = await _issue(app_client, headers, project)
            b = await _issue(app_client, headers, project)
            answers = await asyncio.gather(
                self._patch(app_client, headers, a["id"], parent_id=b["id"]),
                self._patch(app_client, headers, b["id"], parent_id=a["id"]),
            )
            assert sorted(r.status_code for r in answers) == [200, 422]

    async def test_siblings_finishing_together_finish_the_parent(
        self, app_client: httpx.AsyncClient
    ) -> None:
        """각자 상대의 옛 값을 보고 더하면 부모가 50% 에 영영 멈춘다."""
        headers = await _auth(app_client)
        project = await _project(app_client, headers)
        for _ in range(self.ROUNDS):
            top = await _issue(app_client, headers, project)
            parent = await _issue(app_client, headers, project, parent_id=top["id"])
            kids = [
                await _issue(app_client, headers, project, parent_id=parent["id"]) for _ in range(2)
            ]
            answers = await asyncio.gather(
                *[self._patch(app_client, headers, kid["id"], progress=100) for kid in kids]
            )
            assert [r.status_code for r in answers] == [200, 200]
            for issue in (parent, top):
                assert (await self._get(app_client, headers, issue["id"]))["progress"] == 100

    async def test_everything_at_once_does_not_deadlock(
        self, app_client: httpx.AsyncClient
    ) -> None:
        """트리·단건·일괄 편집이 같은 이슈를 다른 순서로 잡는다."""
        headers = await _auth(app_client)
        project = await _project(app_client, headers)
        parent = await _issue(app_client, headers, project)
        kids = [
            (await _issue(app_client, headers, project, parent_id=parent["id"]))["id"]
            for _ in range(4)
        ]
        everyone = [parent["id"], *kids]

        async def bulk(ids: list[str], priority: int) -> httpx.Response:
            return await app_client.post(
                f"{BASE}/issues/bulk",
                json={"issue_ids": ids, "changes": {"priority": priority}},
                headers=headers,
            )

        for turn in range(self.ROUNDS):
            answers = await asyncio.gather(
                bulk(everyone, 1 + turn % 5),
                bulk(everyone[::-1], 1 + (turn + 1) % 5),
                self._patch(app_client, headers, kids[0], progress=turn),
                self._patch(app_client, headers, kids[3], estimate_minutes=turn + 1),
                self._patch(app_client, headers, parent["id"], summary=f"부모 {turn}"),
            )
            assert [r.status_code for r in answers] == [200] * 5, [r.text for r in answers]


class TestKeysThatCannotExist:
    @pytest.mark.parametrize("number", ["99999999999", "²"])
    async def test_it_is_not_found(self, app_client: httpx.AsyncClient, number: str) -> None:
        headers = await _auth(app_client)
        project = await _project(app_client, headers)
        r = await app_client.get(f"{BASE}/issues/by-key/{project['key']}-{number}", headers=headers)
        assert r.status_code in (404, 422), r.text
