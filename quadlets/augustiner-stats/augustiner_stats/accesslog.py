"""Read Caddy's JSON access log into plain request records, one day at a time.

A busy day has well over 100,000 requests and the job runs with a fixed
memory limit, so the reader never holds more than one day: it keeps the time
of the first request of every log part and opens only the parts whose time
span touches the day asked for.
"""

import gzip
import json
import logging
from collections.abc import Iterator, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import cast
from urllib.parse import SplitResult, urlsplit
from zoneinfo import ZoneInfo

LOG = logging.getLogger(__name__)
CURRENT_LOG = "access.log"
ROLLED_LOGS = "access-*.log.gz"
# Caddy writes an entry when a request ends, so neighbouring parts may
# overlap by the length of a slow request; the margin covers that.
PART_OVERLAP = timedelta(minutes=10)

Pool = dict[str, str]


@dataclass(frozen=True, slots=True)
class Request:
    """One handled request, with the time already in the statistics' zone."""

    time: datetime
    ip: str
    host: str
    method: str
    path: str
    query: str
    protocol: str
    status: int
    size: int
    duration: float
    user_agent: str
    referer: str


def _first_header(headers: dict[str, object], name: str) -> str:
    values = headers.get(name)
    if not isinstance(values, list) or not values:
        return ""
    first = cast("list[object]", values)[0]
    return first if isinstance(first, str) else ""


def split_url(text: str) -> SplitResult | None:
    """The parts of a URL the client sent, or None when Python refuses to split it.

    urlsplit raises ValueError for an unclosed "[" in the host part, a
    bracketed host that is no address, or characters that turn into a
    separator under NFKC normalisation. Scanners send such Referer headers;
    one of them must cost its own field, not the whole hourly run.
    """
    try:
        return urlsplit(text)
    except ValueError:
        return None


def _target(uri: str) -> tuple[str, str]:
    """Path and query of a request target.

    Split by hand rather than with urlsplit: the target is a path, so a
    leading "//" ("//wp-login.php") is part of it and no host name, and the
    split cannot fail on whatever a scanner puts there.
    """
    path, _, query = uri.partition("#")[0].partition("?")
    return path or "/", query


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _shared(text: str, pool: Pool | None) -> str:
    """One string object per distinct text of a day.

    A client sends the same User-Agent, host and protocol with every request,
    and most requests ask for a handful of paths; sharing these strings is
    most of what keeps a busy day small in memory.
    """
    if pool is None:
        return text
    return pool.setdefault(text, text)


def parse_line(line: str, zone: ZoneInfo, pool: Pool | None = None) -> Request | None:
    """One log line, or None when it is not a complete request record."""
    try:
        record: object = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(record, dict):
        return None
    entry = cast("dict[str, object]", record)
    request = entry.get("request")
    if not isinstance(request, dict):
        return None
    fields = cast("dict[str, object]", request)
    headers = fields.get("headers")
    header_map = cast("dict[str, object]", headers) if isinstance(headers, dict) else {}
    timestamp = _number(entry.get("ts"))
    status = _number(entry.get("status"))
    ip = fields.get("client_ip") or fields.get("remote_ip")
    host = fields.get("host")
    method = fields.get("method")
    uri = fields.get("uri")
    if (
        timestamp is None
        or status is None
        or not isinstance(ip, str)
        or not isinstance(host, str)
        or not isinstance(method, str)
        or not isinstance(uri, str)
    ):
        return None
    path, query = _target(uri)
    protocol = fields.get("proto")
    return Request(
        time=datetime.fromtimestamp(timestamp, zone),
        ip=_shared(ip, pool),
        host=_shared(host.split(":", 1)[0].lower(), pool),
        method=_shared(method, pool),
        path=_shared(path, pool),
        query=_shared(query, pool),
        protocol=_shared(protocol if isinstance(protocol, str) else "", pool),
        status=int(status),
        size=int(_number(entry.get("size")) or 0),
        duration=_number(entry.get("duration")) or 0.0,
        user_agent=_shared(_first_header(header_map, "User-Agent"), pool),
        referer=_shared(_first_header(header_map, "Referer"), pool),
    )


def log_files(directory: Path) -> list[Path]:
    """The rolled, compressed parts first (oldest name first), then the live file."""
    files = sorted(directory.glob(ROLLED_LOGS))
    current = directory / CURRENT_LOG
    if current.is_file():
        files.append(current)
    return files


def _lines(path: Path) -> Iterator[str]:
    if path.suffix == ".gz":
        with gzip.open(path, "rt", encoding="utf-8", errors="replace") as stream:
            yield from stream
        return
    with path.open(encoding="utf-8", errors="replace") as stream:
        yield from stream


@dataclass(frozen=True, slots=True)
class LogPart:
    """One log file and the time of its first request.

    Caddy rolls the file by size and starts the next one right away, so a
    part ends where the following part starts.
    """

    path: Path
    start: datetime


def _first_request_time(path: Path, zone: ZoneInfo) -> datetime | None:
    for line in _lines(path):
        request = parse_line(line, zone)
        if request is not None:
            return request.time
    return None


def log_parts(directory: Path, zone: ZoneInfo) -> list[LogPart]:
    """The log files in order of time; files without a request are left out."""
    parts: list[LogPart] = []
    for path in log_files(directory):
        start = _first_request_time(path, zone)
        if start is not None:
            parts.append(LogPart(path, start))
    return parts


def _day_span(day: date, zone: ZoneInfo) -> tuple[datetime, datetime]:
    """Midnight to midnight in the zone: 23 or 25 hours when the clock changes."""
    return (
        datetime.combine(day, time(), zone),
        datetime.combine(day + timedelta(days=1), time(), zone),
    )


def parts_for(parts: Sequence[LogPart], day: date, zone: ZoneInfo) -> list[LogPart]:
    """The parts whose time span, with a margin, touches the day."""
    begin, end = _day_span(day, zone)
    chosen: list[LogPart] = []
    for index, part in enumerate(parts):
        if part.start - PART_OVERLAP >= end:
            break
        following = parts[index + 1].start if index + 1 < len(parts) else None
        if following is not None and following + PART_OVERLAP < begin:
            continue
        chosen.append(part)
    return chosen


def open_days(
    parts: Sequence[LogPart], finished: AbstractSet[date], today: date
) -> list[date]:
    """The days before today that the log may hold and that are not closed yet."""
    if not parts:
        return []
    first = (parts[0].start - PART_OVERLAP).date()
    past = (first + timedelta(days=offset) for offset in range((today - first).days))
    return [day for day in past if day not in finished]


def read_day(parts: Sequence[LogPart], day: date, zone: ZoneInfo) -> list[Request]:
    """The requests of one day in order of time, read only from the parts it needs."""
    pool: Pool = {}
    requests: list[Request] = []
    malformed = 0
    for part in parts_for(parts, day, zone):
        for line in _lines(part.path):
            if not line.strip():
                continue
            request = parse_line(line, zone, pool)
            if request is None:
                malformed += 1
                continue
            if request.time.date() == day:
                requests.append(request)
    requests.sort(key=lambda request: request.time)
    if malformed:
        LOG.warning("skipped %d unreadable log lines while reading %s", malformed, day)
    return requests
