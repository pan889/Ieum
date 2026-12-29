"""시간. 서버는 항상 UTC 를 다루고, 표시만 사용자 타임존으로 한다."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, tzinfo
from functools import lru_cache
from zoneinfo import ZoneInfo, available_timezones


def utcnow() -> datetime:
    """timezone-aware 현재 UTC 시각."""
    return datetime.now(UTC)


def in_seconds(seconds: int) -> datetime:
    """지금부터 N초 뒤."""
    return utcnow() + timedelta(seconds=seconds)


@lru_cache(maxsize=1)
def _known_zones() -> frozenset[str]:
    # 파일은 있지만 시간대의 이름이 아닌 것들이다. 브라우저는 이 이름을 던지므로
    # 저장하면 그 사람의 화면이 날짜를 그리다 깨진다.
    return frozenset(available_timezones() - {"localtime", "Factory"})


def is_known_zone(name: str) -> bool:
    """저장해도 되는 IANA 이름인가. 읽는 쪽은 관대하고(`zone_or_utc`) 쓰는 쪽은 엄하다."""
    return name in _known_zones()


def zone_or_utc(name: str | None) -> tzinfo:
    """사용자 타임존 이름을 시간대로. **모르는 이름은 UTC 다.**

    계정에 잘못된 이름이 하나 들어 있다고 그 사람의 검색과 달력이 통째로
    실패하는 쪽이 몇 시간 어긋나는 것보다 나쁘다. `OSError` 까지 보는 이유는
    `"Asia"` 처럼 디렉터리인 이름이 그렇게 실패하기 때문이다.
    """
    try:
        return ZoneInfo(name or "UTC")
    except (KeyError, ValueError, OSError):
        return UTC
