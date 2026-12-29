"""워커 파이프라인: 아웃박스 → 알림·웹훅 큐 → 전송.

이 경로가 비어 있으면 이벤트가 조용히 쌓이기만 한다(실제로 그런 상태였다).

워커는 요청 컨텍스트가 없어 `session_scope()` 로 전역 세션을 연다. 그래서
롤백 픽스처로 격리되지 않고, 테스트가 직접 정리한다. 설정은 바꾸지 않는다 —
`get_settings` 는 lru_cache 라 `__wrapped__` 를 갈아끼워도 캐시된 원본이
호출된다. 워커가 실제 설정을 쓰는 그대로 두고, 시크릿도 같은 설정으로 만든다.
"""

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ieum.core.ids import new_id
from ieum.core.outbox import OutboxEvent
from ieum.core.time import utcnow
from ieum.modules.desk.imap import ImapError, MailBatch, MailItem
from ieum.modules.desk.models import EmailChannel, EmailMessage
from ieum.modules.identity.models import User
from ieum.modules.issues.models import Issue
from ieum.modules.notify import delivery as webhook_delivery
from ieum.modules.notify.models import Notification, Webhook, WebhookDelivery
from ieum.modules.notify.repository import DeliveryRepository
from ieum.modules.org.models import Project
from ieum.worker.tasks import deliver_webhooks, drain_outbox, sweep

pytestmark = pytest.mark.integration

#: 정적 문장으로 둔다. 테이블명을 문자열로 조립하면 lint 가(옳게) 의심한다.
_CLEANUP = (
    text('DELETE FROM "webhook_delivery"'),
    text('DELETE FROM "webhook"'),
    text('DELETE FROM "notification"'),
    text('DELETE FROM "outbox_event"'),
)


@pytest_asyncio.fixture
async def worker_env(engine: object) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """워커가 도는 환경을 흉내낸다 — **기동 배선까지.**

    스윕이 이슈를 만들기 때문에(반복 이슈, A27) 권한 관문이 꽂혀 있어야 한다.
    실제 워커는 `worker.settings.startup` 에서 같은 함수를 부른다. 여기서 빼
    두면 시험만 통과하고 실제 워커는 안 도는 상태가 될 수 있다.
    """
    from ieum.config import get_settings
    from ieum.db import session as session_module
    from ieum.wiring import install_permissions

    install_permissions(get_settings())
    # 운영과 같은 옵션이다(`conftest.session` 참조).
    factory = async_sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)  # type: ignore[arg-type]
    saved_factory = session_module._session_factory
    saved_engine = session_module._engine
    session_module._session_factory = factory
    session_module._engine = engine  # type: ignore[assignment]

    async with factory() as s:
        for statement in _CLEANUP:
            await s.execute(statement)
        await s.commit()

    yield factory

    session_module._session_factory = saved_factory
    session_module._engine = saved_engine


def _encrypt_secret() -> str:
    """워커가 복호화할 수 있어야 하므로 워커와 같은 설정으로 암호화한다."""
    from ieum.config import get_settings
    from ieum.core.crypto import SecretBox

    return SecretBox(
        get_settings().secret_key.get_secret_value(), purpose="notify.webhook"
    ).encrypt("webhook-secret-at-least-16")


async def seed_event(
    factory: async_sessionmaker[AsyncSession],
    *,
    event_type: str = "issue.created",
    with_webhook: bool = False,
    webhook_events: list[str] | None = None,
    webhook_url: str = "http://127.0.0.1:1/never",  # 연결 불가 — 실패 경로용
) -> dict[str, Any]:
    async with factory() as s:
        assignee = User(
            email=f"n-{new_id()}@e.com", display_name="받는이", status="active", locale="ko"
        )
        actor = User(
            email=f"a-{new_id()}@e.com", display_name="행위자", status="active", locale="en"
        )
        project = Project(key=f"W{secrets.token_hex(3).upper()}", name="Worker")
        s.add_all([assignee, actor, project])
        await s.flush()

        if with_webhook:
            s.add(
                Webhook(
                    name=f"hook-{secrets.token_hex(3)}",
                    scope="project",
                    scope_id=project.id,
                    url=webhook_url,
                    secret_enc=_encrypt_secret(),
                    events=webhook_events or [event_type],
                )
            )

        issue_id = new_id()
        s.add(
            OutboxEvent(
                aggregate_type="issue",
                aggregate_id=issue_id,
                event_type=event_type,
                payload={
                    "project_id": str(project.id),
                    "issue_key": f"{project.key}-1",
                    "summary": "워커 확인",
                    "actor_id": str(actor.id),
                    "assignee_id": str(assignee.id),
                },
            )
        )
        await s.commit()
        return {"assignee_id": assignee.id, "actor_id": actor.id, "issue_id": issue_id}


class TestDrainOutbox:
    async def test_marks_events_published(
        self, worker_env: async_sessionmaker[AsyncSession]
    ) -> None:
        await seed_event(worker_env)
        assert await drain_outbox() == 1

        async with worker_env() as s:
            rows = list((await s.execute(select(OutboxEvent))).scalars().all())
        assert len(rows) == 1
        assert rows[0].published_at is not None

    async def test_creates_notification_in_recipient_locale(
        self, worker_env: async_sessionmaker[AsyncSession]
    ) -> None:
        seeded = await seed_event(worker_env)
        await drain_outbox()

        async with worker_env() as s:
            rows = list((await s.execute(select(Notification))).scalars().all())
        assert len(rows) == 1
        assert rows[0].user_id == seeded["assignee_id"]
        # 수신자가 한국어라 한국어로 렌더돼야 한다 (i18n.md 3절).
        assert "생성됨" in rows[0].title

    async def test_actor_gets_no_notification(
        self, worker_env: async_sessionmaker[AsyncSession]
    ) -> None:
        seeded = await seed_event(worker_env)
        await drain_outbox()

        async with worker_env() as s:
            rows = list((await s.execute(select(Notification))).scalars().all())
        assert seeded["actor_id"] not in {r.user_id for r in rows}

    async def test_empty_outbox_is_a_noop(
        self, worker_env: async_sessionmaker[AsyncSession]
    ) -> None:
        assert await drain_outbox() == 0

    async def test_second_run_does_not_reprocess(
        self, worker_env: async_sessionmaker[AsyncSession]
    ) -> None:
        """발행 표시가 안 되면 폴링이 같은 행을 영원히 다시 집는다."""
        await seed_event(worker_env)
        assert await drain_outbox() == 1
        assert await drain_outbox() == 0

        async with worker_env() as s:
            rows = list((await s.execute(select(Notification))).scalars().all())
        assert len(rows) == 1  # 알림도 한 번만

    async def test_unhandled_event_type_is_still_published(
        self, worker_env: async_sessionmaker[AsyncSession]
    ) -> None:
        """아무도 안 듣는 이벤트를 남겨두면 폴링이 매번 같은 행을 집는다."""
        await seed_event(worker_env, event_type="issue.archived")
        assert await drain_outbox() == 1

        async with worker_env() as s:
            rows = list((await s.execute(select(OutboxEvent))).scalars().all())
            notifications = list((await s.execute(select(Notification))).scalars().all())
        assert rows[0].published_at is not None
        assert notifications == []  # archived 는 알림 대상이 아니다


class TestEscalationNotification:
    """규칙이 **지목한 사람**에게 알림이 간다 (C5).

    이 배선이 이 기능의 전부다: `notify` 규칙이 하는 일은 사람을 부르는 것
    하나뿐이고, `_recipients` 가 `to_user_id` 를 안 읽으면 규칙은 아무 일도
    하지 않는다 — 워처도 담당자도 아닌 사람이 지목된 경우가 그렇다.
    """

    async def test_the_named_person_gets_it(
        self, worker_env: async_sessionmaker[AsyncSession]
    ) -> None:
        async with worker_env() as s:
            called = User(
                email=f"esc-{new_id()}@e.com",
                display_name="팀장",
                status="active",
                locale="ko",
            )
            project = Project(key=f"E{secrets.token_hex(3).upper()}", name="Escalation")
            s.add_all([called, project])
            await s.flush()
            issue_id = new_id()
            s.add(
                OutboxEvent(
                    aggregate_type="issue",
                    aggregate_id=issue_id,
                    event_type="desk.sla.escalated",
                    payload={
                        "project_id": str(project.id),
                        "issue_key": f"{project.key}-1",
                        "summary": "에스컬레이션 확인",
                        "policy_id": str(new_id()),
                        "rule": "75:notify",
                        "action": "notify",
                        "at_percent": 80,
                        # 워처도 담당자도 아니다. 규칙이 지목했을 뿐이다.
                        "to_user_id": str(called.id),
                    },
                )
            )
            await s.commit()
            called_id = called.id

        assert await drain_outbox() == 1
        async with worker_env() as s:
            rows = list((await s.execute(select(Notification))).scalars().all())
        assert [row.user_id for row in rows] == [called_id]
        # 조치마다 제목이 다르다 — "마감이 다가온다" 와 "우선순위를 올렸다" 는
        # 받는 사람이 해야 하는 일이 다르다.
        assert "다가옵니다" in rows[0].title
        # 실제로 몇 %에서 돌았는지가 제목에 있다. 워커가 밀렸으면 75% 규칙이
        # 80% 에서 돈다.
        assert "80" in rows[0].title

    async def test_raising_the_priority_tells_the_assignee(
        self, worker_env: async_sessionmaker[AsyncSession]
    ) -> None:
        """`raise_priority` 에는 지목된 사람이 없다. 무엇이 바뀌었는지 알아야
        하는 사람은 담당자다."""
        async with worker_env() as s:
            assignee = User(
                email=f"as-{new_id()}@e.com",
                display_name="담당자",
                status="active",
                locale="ko",
            )
            project = Project(key=f"R{secrets.token_hex(3).upper()}", name="Raise")
            s.add_all([assignee, project])
            await s.flush()
            s.add(
                OutboxEvent(
                    aggregate_type="issue",
                    aggregate_id=new_id(),
                    event_type="desk.sla.escalated",
                    payload={
                        "project_id": str(project.id),
                        "issue_key": f"{project.key}-2",
                        "summary": "우선순위 확인",
                        "policy_id": str(new_id()),
                        "rule": "100:raise_priority",
                        "action": "raise_priority",
                        "at_percent": 100,
                        "priority": 5,
                        "assignee_id": str(assignee.id),
                    },
                )
            )
            await s.commit()
            assignee_id = assignee.id

        await drain_outbox()
        async with worker_env() as s:
            rows = list((await s.execute(select(Notification))).scalars().all())
        assert [row.user_id for row in rows] == [assignee_id]
        assert "올렸습니다" in rows[0].title
        assert "5" in rows[0].title


class TestWebhookQueueing:
    async def test_delivery_row_created_for_subscriber(
        self, worker_env: async_sessionmaker[AsyncSession]
    ) -> None:
        await seed_event(worker_env, with_webhook=True)
        await drain_outbox()

        async with worker_env() as s:
            rows = list((await s.execute(select(WebhookDelivery))).scalars().all())
        assert len(rows) == 1
        assert rows[0].status == "pending"
        assert rows[0].event_type == "issue.created"

    async def test_non_subscribed_event_is_not_queued(
        self, worker_env: async_sessionmaker[AsyncSession]
    ) -> None:
        await seed_event(worker_env, with_webhook=True, webhook_events=["issue.commented"])
        await drain_outbox()

        async with worker_env() as s:
            rows = list((await s.execute(select(WebhookDelivery))).scalars().all())
        assert rows == []


class TestWebhookDelivery:
    async def test_unreachable_endpoint_schedules_retry(
        self, worker_env: async_sessionmaker[AsyncSession]
    ) -> None:
        """연결 실패도 재시도 대상이다. 상대 서버가 잠깐 죽었을 수 있다."""
        await seed_event(worker_env, with_webhook=True)
        await drain_outbox()
        assert await deliver_webhooks() == 1

        async with worker_env() as s:
            row = (await s.execute(select(WebhookDelivery))).scalar_one()
        assert row.status == "pending"
        assert row.attempts == 1
        assert row.error is not None
        assert row.next_retry_at is not None
        assert row.next_retry_at > utcnow()

    async def test_backoff_prevents_immediate_reattempt(
        self, worker_env: async_sessionmaker[AsyncSession]
    ) -> None:
        await seed_event(worker_env, with_webhook=True)
        await drain_outbox()
        await deliver_webhooks()
        assert await deliver_webhooks() == 0

    async def test_disabled_webhook_delivery_is_abandoned(
        self, worker_env: async_sessionmaker[AsyncSession]
    ) -> None:
        await seed_event(worker_env, with_webhook=True)
        await drain_outbox()

        async with worker_env() as s:
            hook = (await s.execute(select(Webhook))).scalar_one()
            hook.enabled = False
            await s.commit()

        await deliver_webhooks()
        async with worker_env() as s:
            row = (await s.execute(select(WebhookDelivery))).scalar_one()
        assert row.status == "abandoned"

    async def test_the_http_call_does_not_hold_the_transaction(
        self,
        worker_env: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """보내는 동안 **트랜잭션이 열려 있으면 안 된다.**

        한 배치가 50건이고 한 건이 최대 10초다. 한 덩어리로 돌리면 응답이
        느린 수신처 몇 개에 트랜잭션 하나가 몇 분씩 열린다 — 커넥션이 묶이는
        것보다, 열린 트랜잭션이 vacuum 의 기준선을 붙잡아 **테이블 전체의
        정리가 밀리는** 쪽이 더 나쁘다.

        재는 법: 보내는 중에 다른 세션에서 그 행을 `FOR UPDATE NOWAIT` 으로
        잡아 본다. 1단계 트랜잭션이 아직 열려 있으면(그 행을 `FOR UPDATE` 로
        쥔 채다) 여기서 바로 실패한다.
        """
        from ieum.worker import tasks as worker_tasks

        await seed_event(worker_env, with_webhook=True)
        await drain_outbox()

        still_locked: list[bool] = []

        async def spy(
            webhook: Any, delivery: Any, secret: str, **kwargs: Any
        ) -> webhook_delivery.DeliveryOutcome:
            async with worker_env() as probe:
                try:
                    await probe.execute(
                        select(WebhookDelivery)
                        .where(WebhookDelivery.id == delivery.id)
                        .with_for_update(nowait=True)
                    )
                    still_locked.append(False)
                except Exception:
                    still_locked.append(True)
                finally:
                    await probe.rollback()
            return webhook_delivery.DeliveryOutcome(ok=True, status_code=200)

        monkeypatch.setattr(worker_tasks.webhook_delivery, "post", spy)
        assert await deliver_webhooks() == 1
        assert still_locked == [False], "보내는 동안 트랜잭션이 열려 있었다"

        # 결과는 그래도 제대로 적혀야 한다 — 트랜잭션을 나눈 대가로 결과를
        # 잃으면 고친 게 아니다.
        async with worker_env() as s:
            row = (await s.execute(select(WebhookDelivery))).scalar_one()
        assert row.status == "delivered"
        assert row.attempts == 1
        assert row.next_retry_at is None

    async def test_a_claimed_row_is_not_picked_up_twice(
        self, worker_env: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """세션을 닫고 보내므로 `FOR UPDATE` 가 더는 지켜 주지 않는다.

        그 자리를 `next_retry_at` 을 앞으로 미는 임대가 대신한다. 임대가 없으면
        워커 두 대가 같은 것을 동시에 보낸다.
        """
        from ieum.worker import tasks as worker_tasks

        await seed_event(worker_env, with_webhook=True)
        await drain_outbox()

        picked: list[int] = []

        async def spy(
            webhook: Any, delivery: Any, secret: str, **kwargs: Any
        ) -> webhook_delivery.DeliveryOutcome:
            # 보내는 사이에 다른 워커가 한 바퀴 돈다. **세션을 반드시 닫는다** —
            # `due()` 는 FOR UPDATE 라, 열어 둔 채 두면 그 락이 남아서 3단계가
            # 영원히 기다린다(붉어야 할 되돌리기 검사가 멈춰 버렸다).
            async with worker_env() as other:
                picked.append(len(await DeliveryRepository(other).due(limit=10)))
                await other.rollback()
            return webhook_delivery.DeliveryOutcome(ok=True, status_code=200)

        monkeypatch.setattr(worker_tasks.webhook_delivery, "post", spy)
        await deliver_webhooks()
        assert picked == [0], "보내는 중인 것을 다른 워커가 또 집었다"

    @pytest.mark.parametrize(
        "bad_url",
        [
            # 이름이 될 수 없는 주소. 이름을 푸는 자리가 `OSError` 가 아닌 것을 낸다.
            "http://a..b/",
            # 이진 응답을 주는 수신처. NUL 은 Postgres 가 받지 않는다.
            "https://93.184.216.34/binary",
        ],
    )
    async def test_one_bad_target_does_not_repeat_the_others(
        self,
        worker_env: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
        bad_url: str,
    ) -> None:
        """**결과를 못 적으면 보낸 것도 안 보낸 것이 된다.** 하나 때문에 배치의
        기록이 통째로 날아가 멀쩡한 웹훅이 15분마다 다시 나갔다."""
        await seed_event(worker_env, with_webhook=True, webhook_url="https://93.184.216.34/ok")
        await seed_event(worker_env, with_webhook=True, webhook_url=bad_url)
        await drain_outbox()

        async def answer(_self: object, url: str, **_kw: object) -> httpx.Response:
            return httpx.Response(200, content=b"\x00\x01" if "binary" in url else b"ok")

        monkeypatch.setattr(httpx.AsyncClient, "post", answer)
        assert await deliver_webhooks() == 2

        async with worker_env() as s:
            rows = list((await s.execute(select(WebhookDelivery))).scalars().all())
        assert [row.attempts for row in rows] == [1, 1]
        assert "delivered" in {row.status for row in rows}

    async def test_undecryptable_secret_does_not_stop_the_batch(
        self, worker_env: async_sessionmaker[AsyncSession]
    ) -> None:
        """키 로테이션이나 다른 키로 만든 DB 복원이면 실제로 생긴다.

        하나가 배치 전체를 멈추면 나머지 웹훅이 영원히 안 나간다.
        """
        await seed_event(worker_env, with_webhook=True)
        await drain_outbox()

        async with worker_env() as s:
            hook = (await s.execute(select(Webhook))).scalar_one()
            hook.secret_enc = "not-a-valid-ciphertext"
            await s.commit()

        assert await deliver_webhooks() == 1
        async with worker_env() as s:
            row = (await s.execute(select(WebhookDelivery))).scalar_one()
            hook = (await s.execute(select(Webhook))).scalar_one()
        assert row.status == "abandoned"
        assert "복호화" in (row.error or "")
        # 고칠 때까지 계속 시도하지 않도록 꺼둔다.
        assert hook.enabled is False


class TestOneBadEventDoesNotTakeTheBatchWithIt:
    """**한 건의 DB 오류가 배치 전체를 되돌렸다.**

    행마다 `except` 가 있었지만, DB 오류가 나면 그 세션은 못 쓰는 상태가 된다.
    `except` 가 적으려던 `attempts` 도 배치 끝의 커밋과 함께 통째로 되돌아갔고,
    그래서 (1) 같은 배치의 멀쩡한 이벤트까지 사라졌고 (2) 재시도 횟수가 안 늘어
    `MAX_ATTEMPTS` 상한이 영원히 안 걸렸다 — 같은 행이 배치마다 되돌아와 매번
    다른 이벤트를 끌고 죽었다.
    """

    async def test_a_db_error_is_contained_to_its_own_row(
        self,
        worker_env: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ieum.worker import tasks as worker_tasks

        poison = await seed_event(worker_env)
        healthy = await seed_event(worker_env)

        real = worker_tasks.handle_issue_event

        async def explode(ctx: Any, envelope: Any) -> list[Any]:
            if envelope.aggregate_id == poison["issue_id"]:
                # 진짜 DB 오류여야 한다 — 파이썬 예외만으로는 세션이 안 죽는다.
                await ctx.session.execute(text("SELECT 1 / 0"))
            result: list[Any] = await real(ctx, envelope)
            return result

        monkeypatch.setattr(worker_tasks, "handle_issue_event", explode)
        assert await drain_outbox() == 2

        async with worker_env() as session:
            rows = {
                row.aggregate_id: row
                for row in (await session.execute(select(OutboxEvent))).scalars().all()
            }
        bad = rows[poison["issue_id"]]
        good = rows[healthy["issue_id"]]

        # 멀쩡한 쪽은 그대로 발행됐다. 여기가 예전에 같이 사라지던 자리다.
        assert good.published_at is not None
        # 죽은 쪽은 안 발행됐고, **재시도 횟수가 늘었다** — 상한이 걸린다.
        assert bad.published_at is None
        assert bad.attempts == 1
        assert bad.last_error


class TestARolledBackEventSendsNoMail:
    """**세이브포인트가 되돌아가도 앞에서 모은 메일은 나갔다.**

    핸들러들이 메일을 배치 전체의 목록에 곧바로 붙였다. 뒤 핸들러(자동화)가
    터지면 그 이벤트의 DB 변경은 세이브포인트와 함께 되돌아가고 이벤트는
    재시도되는데, 목록에 붙은 메일은 그대로 남아 발송됐다 — 그리고 재시도가
    같은 메일을 또 모은다. 고객은 같은 회신을 재시도 횟수만큼 받는다.
    """

    async def test_the_mail_goes_once_after_the_retry_succeeds(
        self,
        worker_env: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ieum.modules.notify.mail import Mail
        from ieum.worker import tasks as worker_tasks

        # `issue.archived` 는 알림을 만들지 않는다 — 여기서 보는 메일은
        # 아래에서 끼워 넣은 회신 메일뿐이다.
        doomed = await seed_event(worker_env, event_type="issue.archived")
        healthy = await seed_event(worker_env, event_type="issue.archived")
        broken = {"yes": True}

        async def reply_mail(_ctx: Any, envelope: Any) -> list[Mail]:
            return [Mail(to=f"{envelope.aggregate_id}@example.com", subject="회신", body="b")]

        async def automation(_ctx: Any, envelope: Any) -> int:
            if broken["yes"] and envelope.aggregate_id == doomed["issue_id"]:
                raise RuntimeError("규칙이 터졌다")
            return 0

        sent: list[Mail] = []

        async def fake_send_all(_settings: Any, mails: list[Mail]) -> int:
            sent.extend(mails)
            return len(mails)

        monkeypatch.setattr(worker_tasks, "collect_reply_mail", reply_mail)
        monkeypatch.setattr(worker_tasks, "handle_automation", automation)
        monkeypatch.setattr(worker_tasks, "send_all", fake_send_all)

        assert await drain_outbox() == 2
        # 터진 이벤트의 메일은 안 나갔다. 멀쩡한 쪽은 나갔다.
        assert [m.to for m in sent] == [f"{healthy['issue_id']}@example.com"]
        async with worker_env() as session:
            row = (
                await session.execute(
                    select(OutboxEvent).where(OutboxEvent.aggregate_id == doomed["issue_id"])
                )
            ).scalar_one()
        assert row.published_at is None and row.attempts == 1

        # 고쳐진 뒤의 재시도에서 **한 번** 나간다.
        broken["yes"] = False
        assert await drain_outbox() == 1
        assert sorted(m.to for m in sent) == sorted(
            [f"{healthy['issue_id']}@example.com", f"{doomed['issue_id']}@example.com"]
        )


class TestOneBadMailDoesNotEatTheRest:
    """**읽음 표시는 커밋한 뒤에 한다.** 그러면 무엇이 잘못되든 메일은 남는다.

    남는 대신 갚을 것이 둘이다: 같은 메일이 두 번 와도 티켓은 하나여야 하고,
    늘 실패하는 한 통이 주기마다 되풀이되어 뒤의 메일을 막으면 안 된다.
    """

    @pytest_asyncio.fixture
    async def mailbox(
        self, worker_env: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
    ) -> AsyncIterator[Mailbox]:
        from ieum.config import get_settings
        from ieum.core.crypto import SecretBox
        from ieum.core.permissions import get_permission_service
        from ieum.worker import tasks as worker_tasks
        from test_desk_inbound import _channel

        box = SecretBox(get_settings().secret_key.get_secret_value(), purpose="desk.email")
        async with worker_env() as session:
            # 다른 시험이 남긴 채널이 같은 메일함을 읽지 않게 한다.
            await session.execute(update(EmailChannel).values(is_enabled=False))
            channel, project = await _channel(session, get_permission_service())
            channel.inbound_password_enc = box.encrypt("imap-password")
            await session.commit()

        made = Mailbox(worker_env, channel_id=channel.id, project_id=project.id)
        monkeypatch.setattr(worker_tasks, "fetch_unseen", made.fetch)
        monkeypatch.setattr(worker_tasks, "mark_seen", made.mark)
        monkeypatch.setattr(worker_tasks, "ObjectStore", _NoStore)
        yield made
        await made.mend_db()

    async def test_a_database_error_stays_with_its_own_message(self, mailbox: Mailbox) -> None:
        """**DB 오류를 낸 세션은 더 못 쓴다.** 그 세션을 커밋하려다 다시 터져
        뒤의 메일이 이 주기에 하나도 안 들어왔다."""
        from ieum.worker import tasks as worker_tasks

        await mailbox.break_db()
        mailbox.put("깨지는 메일", "살아남는 메일")
        assert await worker_tasks.poll_email() == 1
        assert await mailbox.tickets() == ["살아남는 메일"]
        # 실패한 것은 안 읽음으로 남아 한 번 더 기회를 얻는다.
        assert mailbox.unseen() == ["깨지는 메일"]

    async def test_a_message_that_always_fails_is_let_go(self, mailbox: Mailbox) -> None:
        from ieum.worker import tasks as worker_tasks

        await mailbox.break_db()
        mailbox.put("깨지는 메일")
        await worker_tasks.poll_email()
        await worker_tasks.poll_email()
        assert mailbox.unseen() == []
        # 왜 안 들어왔는지는 남는다.
        assert await mailbox.reasons() == ["failed"]

    async def test_a_message_that_failed_once_comes_in_next_time(self, mailbox: Mailbox) -> None:
        from ieum.worker import tasks as worker_tasks

        await mailbox.break_db()
        mailbox.put("깨지는 메일")
        await worker_tasks.poll_email()
        await mailbox.mend_db()
        assert await worker_tasks.poll_email() == 1
        assert await mailbox.tickets() == ["깨지는 메일"]
        assert mailbox.unseen() == []

    async def test_a_mark_that_never_lands_does_not_make_a_second_ticket(
        self, mailbox: Mailbox
    ) -> None:
        """커밋과 읽음 표시 사이에 끊기면 같은 메일이 다시 온다."""
        from ieum.worker import tasks as worker_tasks

        mailbox.put("한 번만")
        mailbox.can_mark = False
        await worker_tasks.poll_email()
        await worker_tasks.poll_email()
        assert await mailbox.tickets() == ["한 번만"]
        assert "ImapError" in (await mailbox.last_error() or "")

        mailbox.can_mark = True
        await worker_tasks.poll_email()
        assert mailbox.unseen() == []
        assert await mailbox.last_error() is None

    async def test_a_half_fetched_batch_is_still_handled(self, mailbox: Mailbox) -> None:
        """받다가 끊겼다. 받은 것은 티켓이 되고, 끊긴 사실은 화면에 남는다."""
        from ieum.worker import tasks as worker_tasks

        mailbox.put("받은 메일")
        mailbox.fetch_error = "가져오다 끊겼다"
        assert await worker_tasks.poll_email() == 1
        assert await mailbox.tickets() == ["받은 메일"]
        assert await mailbox.last_error() == "가져오다 끊겼다"


_MEND_ISSUES = text("DROP TRIGGER IF EXISTS test_break ON issue")
_BREAK_ISSUES = (
    text(
        "CREATE OR REPLACE FUNCTION test_break() RETURNS trigger AS "
        "$$ BEGIN RAISE EXCEPTION 'broken'; END $$ LANGUAGE plpgsql"
    ),
    text(
        "CREATE TRIGGER test_break BEFORE INSERT ON issue FOR EACH ROW "
        "WHEN (NEW.summary LIKE '깨지는%') EXECUTE FUNCTION test_break()"
    ),
)


class _NoStore:
    def __init__(self, *_a: object) -> None: ...

    async def put(self, *_a: object, **_kw: object) -> None: ...


class Mailbox:
    """안 읽은 메일을 **읽음으로 표시할 때까지** 계속 내주는 메일함."""

    def __init__(
        self, factory: async_sessionmaker[AsyncSession], *, channel_id: UUID, project_id: UUID
    ) -> None:
        self._factory = factory
        self._channel_id = channel_id
        self._project_id = project_id
        self._mails: dict[str, tuple[str, bytes]] = {}
        self._seen: set[str] = set()
        self.can_mark = True
        self.fetch_error: str | None = None

    def put(self, *subjects: str) -> None:
        from test_desk_inbound import mail

        for subject in subjects:
            self._mails[str(len(self._mails) + 1)] = (subject, mail(subject=subject))

    def unseen(self) -> list[str]:
        return [subject for uid, (subject, _) in self._mails.items() if uid not in self._seen]

    async def fetch(self, *_a: object, **_kw: object) -> MailBatch:
        items = [
            MailItem(uid=uid, raw=raw)
            for uid, (_, raw) in self._mails.items()
            if uid not in self._seen
        ]
        return MailBatch(items=items, validity="1", error=self.fetch_error)

    async def mark(self, _settings: object, _batch: object, uids: list[str]) -> None:
        if not self.can_mark:
            raise ImapError("읽음으로 표시할 수 없다")
        self._seen.update(uids)

    async def break_db(self) -> None:
        """ "깨지는" 으로 시작하는 이슈를 **DB 가** 거절하게 한다. 파이썬 예외로는
        세션이 안 망가져서 이 버그가 안 보인다."""
        async with self._factory() as session:
            for statement in _BREAK_ISSUES:
                await session.execute(statement)
            await session.commit()

    async def mend_db(self) -> None:
        async with self._factory() as session:
            await session.execute(_MEND_ISSUES)
            await session.commit()

    async def tickets(self) -> list[str]:
        async with self._factory() as session:
            rows = await session.execute(
                select(Issue.summary).where(Issue.project_id == self._project_id)
            )
            return list(rows.scalars())

    async def reasons(self) -> list[str | None]:
        async with self._factory() as session:
            rows = await session.execute(
                select(EmailMessage.skipped_reason).where(
                    EmailMessage.channel_id == self._channel_id
                )
            )
            return list(rows.scalars())

    async def last_error(self) -> str | None:
        async with self._factory() as session:
            channel = await session.get(EmailChannel, self._channel_id)
            assert channel is not None
            return channel.last_error


class TestOneStageDoesNotStarveTheRest:
    """**앞 단계 하나가 터지면 뒤가 통째로 굶었다.**

    단계는 서로 독립인데 한 줄로 이어져 있었다. 아웃박스가 막히면 SLA 시계도,
    받은 메일도, 반복 이슈도 며칠씩 멈추는데 화면은 멀쩡하다.
    """

    async def test_the_later_stages_still_run(
        self,
        worker_env: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ieum.worker import tasks as worker_tasks

        ran: list[str] = []

        async def boom() -> int:
            raise RuntimeError("드레인이 막혔다")

        def note(name: str, real: Any) -> Any:
            async def wrapped() -> int:
                ran.append(name)
                count: int = await real()
                return count

            return wrapped

        monkeypatch.setattr(worker_tasks, "drain_outbox", boom)
        for name in ("sweep_sla", "poll_email", "run_due_recurrences"):
            monkeypatch.setattr(worker_tasks, name, note(name, getattr(worker_tasks, name)))

        with pytest.raises(worker_tasks.SweepStageError) as exc:
            await sweep()
        assert "outbox" in str(exc.value)
        assert ran == ["sweep_sla", "poll_email", "run_due_recurrences"]

    async def test_the_heartbeat_says_what_broke(
        self,
        worker_env: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """무엇이 터졌는지 안 적으면 "돌다가 터졌다" 만 남는다."""
        from ieum.core.heartbeat import all_beats
        from ieum.worker import tasks as worker_tasks

        async def boom() -> int:
            raise RuntimeError("드레인이 막혔다")

        monkeypatch.setattr(worker_tasks, "drain_outbox", boom)
        with pytest.raises(worker_tasks.SweepStageError):
            await sweep()

        async with worker_env() as session:
            rows = await all_beats(session)
        assert rows[0].last_error is not None
        assert "outbox" in rows[0].last_error


class TestSweep:
    """스윕이 무엇을 돌리는지 **정확한 사전으로** 못 박는다.

    파이프라인을 더하면 이 시험이 붉어지는 것이 의도다 — 더한 사람이 그것을
    보고 여기 적어야 하고, 그러면 스윕이 무엇을 하는지 한 자리에 남는다.
    SLA 위반 스윕(C4)·에스컬레이션 스윕(C5)·메일 수신(C6)을 더할 때 실제로
    붉어졌다. 세 번 다 이 시험이 먼저 알려 줬다.
    """

    async def test_runs_both_pipelines(self, worker_env: async_sessionmaker[AsyncSession]) -> None:
        await seed_event(worker_env, with_webhook=True)
        assert await sweep() == {
            "outbox": 1,
            "webhooks": 1,
            "attachments": 0,
            "sla_breaches": 0,
            "sla_escalations": 0,
            "emails": 0,
            "sprints": 0,
            "recurrences": 0,
        }

    async def test_it_leaves_a_heartbeat(
        self, worker_env: async_sessionmaker[AsyncSession]
    ) -> None:
        """**워커가 죽으면 아무 일도 안 일어나는데 화면은 멀쩡하다.**

        밖에서 그것을 알 수 있는 유일한 방법이 이 한 줄이다 — 없으면 로그를
        읽는 사람만 알 수 있고, 아무도 안 읽는다.
        """
        from ieum.core.heartbeat import all_beats

        await sweep()
        async with worker_env() as session:
            rows = await all_beats(session)
        assert [row.task for row in rows] == ["sweep"]
        assert rows[0].last_error is None
        assert rows[0].duration_seconds >= 0

    async def test_idle_sweep_is_cheap(self, worker_env: async_sessionmaker[AsyncSession]) -> None:
        assert await sweep() == {
            "outbox": 0,
            "webhooks": 0,
            "attachments": 0,
            "sla_breaches": 0,
            "sla_escalations": 0,
            "emails": 0,
            "sprints": 0,
            "recurrences": 0,
        }
