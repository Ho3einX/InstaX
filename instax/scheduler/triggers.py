"""Schedule triggers. All computations take and return timezone-aware UTC datetimes.

Wall-clock triggers (daily, weekly, monthly, cron, Jalali) are evaluated in the
trigger's IANA timezone via :mod:`zoneinfo`, so "18:00 Asia/Tehran" stays
18:00 local time across DST changes.
"""

from __future__ import annotations

import calendar
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from typing import Any, ClassVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from instax.exceptions import InvalidTriggerError

UTC = timezone.utc
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$")


def get_tz(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise InvalidTriggerError(f"unknown timezone {name!r}") from exc


def parse_time(value: str | time) -> time:
    if isinstance(value, time):
        return value
    m = _TIME_RE.match(value.strip())
    if not m:
        raise InvalidTriggerError(f"invalid time {value!r}; use HH:MM or HH:MM:SS")
    h, mi, s = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
    if h > 23 or mi > 59 or s > 59:
        raise InvalidTriggerError(f"invalid time {value!r}")
    return time(h, mi, s)


def to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        raise InvalidTriggerError("naive datetimes are ambiguous; pass a timezone-aware datetime")
    return dt.astimezone(UTC)


def _local(y: int, mo: int, d: int, t: time, tz: ZoneInfo) -> datetime:
    return datetime(y, mo, d, t.hour, t.minute, t.second, tzinfo=tz)


class Trigger(ABC):
    kind: ClassVar[str] = ""
    registry: ClassVar[dict[str, type[Trigger]]] = {}

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if cls.kind:
            Trigger.registry[cls.kind] = cls

    @abstractmethod
    def next_fire(self, after: datetime) -> datetime | None:
        """First fire time strictly after ``after`` (UTC aware), or None when finished."""

    @abstractmethod
    def params(self) -> dict[str, Any]: ...

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, **self.params()}

    @staticmethod
    def from_dict(data: dict[str, Any]) -> Trigger:
        data = dict(data)
        kind = data.pop("kind", None)
        cls = Trigger.registry.get(str(kind))
        if cls is None:
            raise InvalidTriggerError(f"unknown trigger kind {kind!r}")
        return cls.from_params(data)

    @classmethod
    def from_params(cls, params: dict[str, Any]) -> Trigger:
        return cls(**params)

    def describe(self) -> str:
        return f"{self.kind}({', '.join(f'{k}={v}' for k, v in self.params().items())})"

    def upcoming(self, count: int, after: datetime | None = None) -> list[datetime]:
        out: list[datetime] = []
        cursor = after or datetime.now(UTC)
        for _ in range(count):
            nxt = self.next_fire(cursor)
            if nxt is None:
                break
            out.append(nxt)
            cursor = nxt
        return out


@dataclass
class OnceTrigger(Trigger):
    run_at: datetime
    kind: ClassVar[str] = "once"

    def __post_init__(self) -> None:
        if isinstance(self.run_at, str):
            self.run_at = datetime.fromisoformat(self.run_at)
        self.run_at = to_utc(self.run_at)

    def next_fire(self, after: datetime) -> datetime | None:
        return self.run_at if self.run_at > after else None

    def params(self) -> dict[str, Any]:
        return {"run_at": self.run_at.isoformat()}


@dataclass
class IntervalTrigger(Trigger):
    seconds: float
    start: datetime | None = None
    end: datetime | None = None
    kind: ClassVar[str] = "interval"

    def __post_init__(self) -> None:
        if self.seconds <= 0:
            raise InvalidTriggerError("interval must be positive")
        if isinstance(self.start, str):
            self.start = datetime.fromisoformat(self.start)
        if isinstance(self.end, str):
            self.end = datetime.fromisoformat(self.end)
        self.start = to_utc(self.start) if self.start else None
        self.end = to_utc(self.end) if self.end else None

    def next_fire(self, after: datetime) -> datetime | None:
        anchor = self.start or after
        if after < anchor:
            nxt = anchor
        else:
            steps = int((after - anchor).total_seconds() // self.seconds) + 1
            nxt = anchor + timedelta(seconds=steps * self.seconds)
        if self.end and nxt > self.end:
            return None
        return nxt

    def params(self) -> dict[str, Any]:
        return {
            "seconds": self.seconds,
            "start": self.start.isoformat() if self.start else None,
            "end": self.end.isoformat() if self.end else None,
        }


@dataclass
class DailyTrigger(Trigger):
    at: str
    tz: str = "UTC"
    kind: ClassVar[str] = "daily"

    def __post_init__(self) -> None:
        self._time = parse_time(self.at)
        self._tz = get_tz(self.tz)

    def next_fire(self, after: datetime) -> datetime | None:
        local = after.astimezone(self._tz)
        day = local.date()
        for i in range(3):
            d = day + timedelta(days=i)
            cand = _local(d.year, d.month, d.day, self._time, self._tz).astimezone(UTC)
            if cand > after:
                return cand
        return None

    def params(self) -> dict[str, Any]:
        return {"at": self.at, "tz": self.tz}


@dataclass
class WeeklyTrigger(Trigger):
    days: list[str]
    at: str
    tz: str = "UTC"
    kind: ClassVar[str] = "weekly"

    def __post_init__(self) -> None:
        if isinstance(self.days, str):
            self.days = [d.strip() for d in self.days.split(",")]
        try:
            self._days = {WEEKDAYS.index(d.lower()[:3]) for d in self.days}
        except ValueError as exc:
            raise InvalidTriggerError(f"invalid weekday in {self.days!r}; use mon..sun") from exc
        if not self._days:
            raise InvalidTriggerError("weekly trigger needs at least one day")
        self._time = parse_time(self.at)
        self._tz = get_tz(self.tz)

    def next_fire(self, after: datetime) -> datetime | None:
        day = after.astimezone(self._tz).date()
        for i in range(9):
            d = day + timedelta(days=i)
            if d.weekday() in self._days:
                cand = _local(d.year, d.month, d.day, self._time, self._tz).astimezone(UTC)
                if cand > after:
                    return cand
        return None

    def params(self) -> dict[str, Any]:
        return {"days": [WEEKDAYS[d] for d in sorted(self._days)], "at": self.at, "tz": self.tz}


@dataclass
class MonthlyTrigger(Trigger):
    """Fires on ``day`` of every month (``-1`` = last day). Days past the month end use the last day."""

    day: int
    at: str
    tz: str = "UTC"
    kind: ClassVar[str] = "monthly"

    def __post_init__(self) -> None:
        if not (self.day == -1 or 1 <= self.day <= 31):
            raise InvalidTriggerError("monthly day must be 1..31 or -1 for the last day")
        self._time = parse_time(self.at)
        self._tz = get_tz(self.tz)

    def next_fire(self, after: datetime) -> datetime | None:
        local = after.astimezone(self._tz)
        y, m = local.year, local.month
        for _ in range(14):
            last = calendar.monthrange(y, m)[1]
            d = last if self.day == -1 else min(self.day, last)
            cand = _local(y, m, d, self._time, self._tz).astimezone(UTC)
            if cand > after:
                return cand
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        return None

    def params(self) -> dict[str, Any]:
        return {"day": self.day, "at": self.at, "tz": self.tz}


# --------------------------------------------------------------------------- cron
_MACROS = {
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
    "@monthly": "0 0 1 * *",
    "@weekly": "0 0 * * 0",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@hourly": "0 * * * *",
}


def _parse_field(spec: str, lo: int, hi: int, names: tuple[str, ...] | None = None, dow: bool = False) -> set[int]:
    values: set[int] = set()

    def num(tok: str) -> int:
        tok = tok.lower()
        if names and tok[:3] in names and not tok.isdigit():
            return names.index(tok[:3]) + (0 if dow else lo)
        try:
            v = int(tok)
        except ValueError as exc:
            raise InvalidTriggerError(f"invalid cron value {tok!r}") from exc
        return v

    for part in spec.split(","):
        step = 1
        has_step = "/" in part
        if has_step:
            part, step_s = part.split("/", 1)
            step = int(step_s)
            if step <= 0:
                raise InvalidTriggerError("cron step must be positive")
        if part in ("*", ""):
            start, end = lo, hi
        elif "-" in part:
            a, b = part.split("-", 1)
            start, end = num(a), num(b)
        else:
            start = num(part)
            end = hi if has_step else start
        if start < lo or end > hi or start > end:
            raise InvalidTriggerError(f"cron field {spec!r} out of range {lo}-{hi}")
        values.update(range(start, end + 1, step))
    if dow and 7 in values:
        values.discard(7)
        values.add(0)
    return values


@dataclass
class CronTrigger(Trigger):
    """Standard 5-field cron: minute hour day-of-month month day-of-week (0 or 7 = Sunday)."""

    expr: str
    tz: str = "UTC"
    kind: ClassVar[str] = "cron"

    def __post_init__(self) -> None:
        expr = _MACROS.get(self.expr.strip().lower(), self.expr.strip())
        parts = expr.split()
        if len(parts) != 5:
            raise InvalidTriggerError(f"cron expression needs 5 fields, got {self.expr!r}")
        self._minute = _parse_field(parts[0], 0, 59)
        self._hour = _parse_field(parts[1], 0, 23)
        self._dom = _parse_field(parts[2], 1, 31)
        self._month = _parse_field(parts[3], 1, 12, MONTHS)
        sun_first = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")
        self._dow = _parse_field(parts[4], 0, 7, sun_first, dow=True)
        self._dom_any = parts[2] == "*"
        self._dow_any = parts[4] == "*"
        self._tz = get_tz(self.tz)

    def _day_ok(self, d: datetime) -> bool:
        cron_dow = (d.weekday() + 1) % 7
        dom_ok = d.day in self._dom
        dow_ok = cron_dow in self._dow
        if self._dom_any and self._dow_any:
            return True
        if self._dom_any:
            return dow_ok
        if self._dow_any:
            return dom_ok
        return dom_ok or dow_ok  # classic cron: either matches

    def next_fire(self, after: datetime) -> datetime | None:
        local = after.astimezone(self._tz).replace(tzinfo=None, second=0, microsecond=0) + timedelta(minutes=1)
        limit = local + timedelta(days=366 * 5)
        cur = local
        while cur <= limit:
            if cur.month not in self._month:
                y, m = (cur.year + 1, 1) if cur.month == 12 else (cur.year, cur.month + 1)
                cur = datetime(y, m, 1)
                continue
            if not self._day_ok(cur):
                cur = datetime(cur.year, cur.month, cur.day) + timedelta(days=1)
                continue
            if cur.hour not in self._hour:
                cur = datetime(cur.year, cur.month, cur.day, cur.hour) + timedelta(hours=1)
                continue
            if cur.minute not in self._minute:
                cur += timedelta(minutes=1)
                continue
            cand = cur.replace(tzinfo=self._tz).astimezone(UTC)
            if cand > after:
                return cand
            cur += timedelta(minutes=1)
        return None

    def params(self) -> dict[str, Any]:
        return {"expr": self.expr, "tz": self.tz}


# --------------------------------------------------------------------------- jalali (optional)
def _jdatetime() -> Any:
    try:
        import jdatetime  # type: ignore[import-not-found,unused-ignore]
    except ImportError as exc:
        raise InvalidTriggerError(
            "Jalali (Persian) calendar support needs the extra: pip install 'instax[jalali]'"
        ) from exc
    return jdatetime


@dataclass
class JalaliMonthlyTrigger(Trigger):
    """Fires on a day of every Jalali (Solar Hijri) month, e.g. the 1st of each Persian month."""

    day: int
    at: str
    tz: str = "Asia/Tehran"
    kind: ClassVar[str] = "jalali_monthly"

    def __post_init__(self) -> None:
        if not (self.day == -1 or 1 <= self.day <= 31):
            raise InvalidTriggerError("jalali day must be 1..31 or -1 for the last day")
        self._time = parse_time(self.at)
        self._tz = get_tz(self.tz)
        self._jd = _jdatetime()

    def next_fire(self, after: datetime) -> datetime | None:
        jd = self._jd
        local = after.astimezone(self._tz)
        j = jd.date.fromgregorian(date=local.date())
        y, m = j.year, j.month
        for _ in range(14):
            month_len = jd.j_days_in_month[m - 1]
            if m == 12 and jd.date(y, 1, 1).isleap():
                month_len = 30
            d = month_len if self.day == -1 else min(self.day, month_len)
            g = jd.date(y, m, d).togregorian()
            cand = _local(g.year, g.month, g.day, self._time, self._tz).astimezone(UTC)
            if cand > after:
                return cand
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        return None

    def params(self) -> dict[str, Any]:
        return {"day": self.day, "at": self.at, "tz": self.tz}


def jalali_to_datetime(value: str, tz: str = "Asia/Tehran") -> datetime:
    """Convert ``"1405-01-01 10:30"`` (Jalali) to an aware datetime."""
    jd = _jdatetime()
    date_part, _, time_part = value.strip().partition(" ")
    try:
        y, m, d = (int(x) for x in date_part.replace("/", "-").split("-"))
    except ValueError as exc:
        raise InvalidTriggerError(f"invalid Jalali date {value!r}; use YYYY-MM-DD [HH:MM]") from exc
    t = parse_time(time_part) if time_part else time(0, 0)
    g = jd.date(y, m, d).togregorian()
    return _local(g.year, g.month, g.day, t, get_tz(tz))


__all__ = [
    "UTC",
    "CronTrigger",
    "DailyTrigger",
    "IntervalTrigger",
    "JalaliMonthlyTrigger",
    "MonthlyTrigger",
    "OnceTrigger",
    "Trigger",
    "WeeklyTrigger",
    "get_tz",
    "jalali_to_datetime",
    "parse_time",
]
