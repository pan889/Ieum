"""IMAP 으로 메일을 가져온다 (feature-map C6).

**`imaplib` 을 쓰고 스레드에서 돈다.** 표준 라이브러리의 IMAP 은 동기이고,
비동기 대안을 하나 더 들이는 대신 `asyncio.to_thread` 로 감싼다 — 워커는
주기마다 한 번 도는 폴링이라 동시성이 필요한 자리가 아니다.

가져오는 것과 처리하는 것을 나눈다: 여기는 **바이트만** 돌려주고, 티켓으로
만드는 판단은 `inbound.py` 가 한다. 그래야 처리 쪽을 실제 메일 서버 없이
시험할 수 있다.
"""

from __future__ import annotations

import asyncio
import imaplib
from dataclasses import dataclass
from typing import Any

from ieum.core.logging import get_logger

log = get_logger(__name__)

#: 한 주기에 가져올 통 수. 밀린 메일함이 워커를 한 주기 내내 붙잡지 않게 한다.
FETCH_LIMIT = 50

#: 연결·명령 타임아웃(초). 응답 없는 서버가 워커를 영원히 세우지 않게 한다.
TIMEOUT = 20

#: 한 주기에 다시 붙어 보는 횟수. 끊길 때마다 다시 붙으면 죽어 가는 서버
#: 하나가 스윕을 붙잡는다.
MAX_DROPS = 3


class ImapError(Exception):
    """가져오지 못했다. 부르는 쪽이 채널에 이유를 적어 화면에 보여 준다."""


@dataclass(frozen=True, slots=True)
class ImapSettings:
    host: str
    user: str
    password: str
    port: int = 993
    folder: str = "INBOX"
    #: 평문 IMAP 을 쓸 것인가. **기본은 아니다** — 비밀번호가 그대로 나간다.
    use_ssl: bool = True

    @classmethod
    def parse(cls, inbound: dict[str, Any], password: str) -> ImapSettings:
        """저장된 설정에서. 모양이 아니면 `ImapError`.

        비밀번호를 **따로 받는다.** 설정 JSONB 에 넣으면 그 사전이 API 응답과
        로그에 그대로 실린다 (models.py 의 `inbound_password_enc` 참고).
        """
        host = str(inbound.get("host") or "").strip()
        user = str(inbound.get("user") or "").strip()
        if not host or not user:
            raise ImapError("호스트와 사용자가 필요하다")
        try:
            port = int(inbound.get("port") or 993)
        except (TypeError, ValueError) as exc:
            raise ImapError("포트가 숫자가 아니다") from exc
        return cls(
            host=host,
            user=user,
            password=password,
            port=port,
            folder=str(inbound.get("folder") or "INBOX"),
            use_ssl=bool(inbound.get("use_ssl", True)),
        )


@dataclass(frozen=True, slots=True)
class MailItem:
    """메일 한 통의 원문과, 나중에 읽음으로 표시할 때 부를 이름."""

    uid: str
    raw: bytes


@dataclass(frozen=True, slots=True)
class MailBatch:
    """한 번에 가져온 것.

    `error` 가 있어도 `items` 는 온전하다 — 도중에 끊겼지만 그때까지 받은 것은
    그대로 처리한다.
    """

    items: list[MailItem]
    #: 메일함의 세대. 이 값이 바뀌면 같은 UID 가 다른 메일을 가리킨다.
    validity: str = ""
    error: str | None = None


async def fetch_unseen(settings: ImapSettings, *, limit: int = FETCH_LIMIT) -> MailBatch:
    """읽지 않은 메일의 원문들. **읽음으로 표시하지 않는다.**

    표시는 티켓으로 만들어 커밋한 뒤에 `mark_seen` 이 한다. 여기서 표시하면
    그 뒤로 무엇이 잘못되든(연결이 끊기거나, 처리가 터지거나, 워커가 죽거나)
    그 메일은 읽음으로 남아 사라진다. 대신 같은 메일이 두 번 올 수 있고, 그건
    `inbound.py` 가 Message-ID 로 거른다.
    """
    return await asyncio.to_thread(_fetch, settings, limit)


async def mark_seen(settings: ImapSettings, batch: MailBatch, uids: list[str]) -> None:
    """처리를 끝낸 메일을 읽음으로 표시한다. 못 하면 `ImapError`."""
    await asyncio.to_thread(_mark, settings, batch.validity, uids)


def _fetch(settings: ImapSettings, limit: int) -> MailBatch:
    client, validity = _open(settings)
    items: list[MailItem] = []
    error: str | None = None
    drops = 0
    try:
        status, data = client.uid("SEARCH", "UNSEEN")
        if status != "OK":
            raise ImapError("검색이 실패했다")
        # 응답은 bytes 인데 명령은 str 을 받는다. 한 번에 옮긴다.
        uids = [uid.decode(errors="replace") for uid in (data[0] or b"").split()][:limit]
        for uid in uids:
            try:
                raw = _fetch_one(client, uid)
            except (imaplib.IMAP4.abort, OSError) as exc:
                # 연결이 끊겼다. 다시 붙어 **다음 통부터** 잇는다 — 이 통에서
                # 늘 끊기는 것이면, 처음부터 다시 해서는 뒤의 메일이 영원히
                # 안 들어온다. 이 통은 안 읽음으로 남아 다음 주기가 또 해 본다.
                error = f"가져오다 끊겼다: {type(exc).__name__}"
                log.warning("desk.imap.dropped", uid=uid, error=type(exc).__name__)
                drops += 1
                if drops > MAX_DROPS:
                    break
                _close(client)
                try:
                    client, again = _open(settings)
                except ImapError as reopen:
                    error = str(reopen)
                    break
                if again != validity:
                    break
                continue
            if raw is not None:
                items.append(MailItem(uid=uid, raw=raw))
    except (imaplib.IMAP4.error, OSError) as exc:
        raise ImapError(f"메일함을 읽을 수 없다: {type(exc).__name__}") from exc
    finally:
        _close(client)
    return MailBatch(items=items, validity=validity, error=error)


def _fetch_one(client: imaplib.IMAP4, uid: str) -> bytes | None:
    """한 통의 원문. 서버가 안 주면 `None`, 연결이 끊겼으면 예외다."""
    try:
        # `RFC822` 나 `BODY[]` 로 받으면 **서버가 스스로** 읽음으로 표시한다.
        status, payload = client.uid("FETCH", uid, "(BODY.PEEK[])")
    except imaplib.IMAP4.abort:
        raise
    except imaplib.IMAP4.error as exc:
        log.warning("desk.imap.fetch_failed", uid=uid, error=type(exc).__name__)
        return None
    raw = _raw_of(payload) if status == "OK" else None
    if raw is None:
        log.warning("desk.imap.fetch_failed", uid=uid)
    return raw


def _mark(settings: ImapSettings, validity: str, uids: list[str]) -> None:
    client, now = _open(settings)
    try:
        if now != validity:
            # 그 사이 메일함이 새로 만들어졌다. 같은 UID 가 **아직 안 읽은 다른
            # 메일**일 수 있어 표시하지 않는다. 다시 받아도 중복은 걸러진다.
            return
        status, _ = client.uid("STORE", ",".join(uids), "+FLAGS", "(\\Seen)")
    except (imaplib.IMAP4.error, OSError) as exc:
        raise ImapError(f"읽음으로 표시할 수 없다: {type(exc).__name__}") from exc
    finally:
        _close(client)
    if status != "OK":
        raise ImapError("읽음으로 표시할 수 없다")


def _open(settings: ImapSettings) -> tuple[imaplib.IMAP4, str]:
    """붙어서 폴더까지 연다. `(연결, UIDVALIDITY)`."""
    client = _connect(settings)
    try:
        status, _ = client.select(settings.folder)
        if status != "OK":
            raise ImapError(f"폴더를 열 수 없다: {settings.folder}")
        _, data = client.response("UIDVALIDITY")
    except (imaplib.IMAP4.error, OSError) as exc:
        _close(client)
        raise ImapError(f"폴더를 열 수 없다: {type(exc).__name__}") from exc
    except ImapError:
        _close(client)
        raise
    value = data[0] if data else None
    return client, value.decode(errors="replace") if isinstance(value, bytes) else ""


def _connect(settings: ImapSettings) -> imaplib.IMAP4:
    client: imaplib.IMAP4 | None = None
    try:
        if settings.use_ssl:
            client = imaplib.IMAP4_SSL(settings.host, settings.port, timeout=TIMEOUT)
        else:
            # 평문은 설정에서 명시적으로 켜야만 쓴다. 비밀번호가 그대로 나가
            # 므로 개발 스택이나 사내망 말고는 쓸 자리가 없다.
            client = imaplib.IMAP4(settings.host, settings.port, timeout=TIMEOUT)
        client.login(settings.user, settings.password)
    except imaplib.IMAP4.error as exc:
        # **붙은 소켓을 닫고 올린다.** 안 닫으면 로그인이 실패할 때마다 연결이
        # 하나씩 샌다 — 폴링은 15초마다 돌므로 비밀번호가 틀린 채널 하나가
        # 하룻밤에 오천 개를 남긴다. 시험을 붙이다 드러났다: 가짜 서버의
        # 핸들러가 끊기지 않아 종료가 멈췄다.
        _close(client)
        # **비밀번호를 로그에 남기지 않는다.** 예외 문자열에 서버가 보낸 응답이
        # 들어오는데, 로그인 실패 응답에 사용자 이름이 섞이는 서버가 있다.
        raise ImapError(f"로그인할 수 없다: {type(exc).__name__}") from exc
    except OSError as exc:
        _close(client)
        raise ImapError(f"연결할 수 없다: {type(exc).__name__}") from exc
    return client


def _close(client: imaplib.IMAP4 | None) -> None:
    """닫기가 실패해도 넘어간다. 이미 가져온 메일을 잃을 이유가 없다.

    **삼키지 않고 로그로 남긴다.** 닫기가 매번 실패하는 서버는 연결이 새고
    있다는 신호이고, 조용히 지나가면 그 사실을 알 방법이 없다.

    로그인 전에 실패하면 `client` 가 없을 수 있다 — 그때는 할 일이 없다.
    """
    if client is None:
        return
    for step, action in (("close", client.close), ("logout", client.logout)):
        try:
            action()
        except Exception as exc:
            log.debug("desk.imap.close_failed", step=step, error=type(exc).__name__)


def _raw_of(payload: list[Any]) -> bytes | None:
    """`fetch` 응답에서 원문 바이트를 꺼낸다.

    응답 모양이 서버마다 다르다: `[(b'1 (RFC822 {123}', b'...raw...'), b')']`
    가 흔하지만 튜플이 여러 개 오기도 한다. **첫 바이트 덩어리**를 쓴다.
    """
    for item in payload:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], bytes):
            return item[1]
    return None
