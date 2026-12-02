"""One hourly run: read the raw log, close past days, render the dashboard.

Days are read and processed one after the other, never together: after a
pause the run may have to close several busy days, and the memory limit of
the container must hold only the largest of them.

Data directory layout:
  state/   month secrets and the queue of closed days for GoAccess
  days/    per closed day: summary (JSON) and the two GoAccess line files
  current/ the same for the day in progress, rewritten every run
  geo/     the address tables and databases of the geodata job
"""

import gzip
import logging
import shutil
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from augustiner_stats.accesslog import (
    LogPart,
    Request,
    log_parts,
    open_days,
    read_day,
)
from augustiner_stats.classify import (
    ClientKey,
    classify_client,
    client_key,
    group_by_client,
)
from augustiner_stats.dashboard import Site, Tab, render_archive, render_period
from augustiner_stats.days import (
    UNKNOWN_COUNTRY,
    DaySummary,
    Person,
    Program,
    goaccess_line,
    read_summary,
    summarize,
    write_summary,
)
from augustiner_stats.ipranges import AddressLookup
from augustiner_stats.pages import page_titles
from augustiner_stats.periods import build_dashboard
from augustiner_stats.pseudonym import (
    MonthSecrets,
    month_of,
    pseudonymous_address,
    visitor_id,
)
from augustiner_stats.useragent import parse_agent, reduced_header

LOG = logging.getLogger(__name__)
PEOPLE_DAYS = 25 * 31
PROGRAM_DAYS = 90
PEOPLE = "menschen"
PROGRAMS = "automatisch"
QUEUE = "goaccess-queue"
SITE_TITLE = "Besucherstatistik augustinerkirche.at"
SITE_NAME = "Augustinerkirche Wien"
NO_USER = "-"


class NotEnoughSpaceError(RuntimeError):
    """The disk is too full to write more statistics safely."""


@dataclass(frozen=True)
class Settings:
    logs: Path
    data: Path
    www: Path
    site: Path
    own_hosts: frozenset[str]
    zone: ZoneInfo
    min_free_mb: int


@dataclass(frozen=True)
class Geodata:
    """The address tables of the geodata job; missing ones answer nothing."""

    countries: AddressLookup
    datacenters: AddressLookup

    @classmethod
    def load(cls, directory: Path) -> "Geodata":
        return cls(
            countries=AddressLookup(
                directory / "country-v4.bin", directory / "country-v6.bin"
            ),
            datacenters=AddressLookup(
                directory / "datacenter-v4.bin", directory / "datacenter-v6.bin"
            ),
        )

    def country(self, ip: str) -> str:
        return self.countries.lookup(ip) or UNKNOWN_COUNTRY

    def is_datacenter(self, ip: str) -> bool:
        return self.datacenters.lookup(ip) is not None


@dataclass(frozen=True, slots=True)
class LineFields:
    """How the GoAccess lines of one client read: which file, address, user, agent."""

    report: str
    address: str
    user: str
    agent: str


@dataclass(frozen=True)
class DayResult:
    """A processed day; its GoAccess lines are made while they are written.

    Building all lines up front would hold a second copy of the day in
    memory, which is what a busy day cannot afford.
    """

    summary: DaySummary
    requests: Sequence[Request]
    clients: Mapping[ClientKey, LineFields]

    def lines(self, report: str) -> Iterator[str]:
        """The day's lines for one report, in order of time."""
        for request in self.requests:
            fields = self.clients[client_key(request)]
            if fields.report == report:
                yield goaccess_line(request, fields.address, fields.user, fields.agent)


def process_day(
    day: date,
    requests: Sequence[Request],
    secret: bytes,
    geodata: Geodata,
    own_hosts: frozenset[str],
) -> DayResult:
    """Classifies the day's clients; requests must be in order of time."""
    people: list[Person] = []
    programs: list[Program] = []
    clients: dict[ClientKey, LineFields] = {}
    for key, client in group_by_client(requests).items():
        ip, agent = key
        address = pseudonymous_address(ip, secret)
        category = classify_client(client, geodata.is_datacenter)
        if category is None:
            header = reduced_header(parse_agent(agent))
            people.append(
                Person(visitor_id(ip, agent, secret), geodata.country(ip), client)
            )
            clients[key] = LineFields(PEOPLE, address, NO_USER, header)
            continue
        programs.append(Program(category.value, len(client)))
        clients[key] = LineFields(PROGRAMS, address, category.token, agent)
    return DayResult(
        summary=summarize(day, people, programs, own_hosts),
        requests=requests,
        clients=clients,
    )


# --- files ---------------------------------------------------------------------


def _write_text(path: Path, text: str) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def _write_lines(path: Path, lines: Iterable[str]) -> None:
    """Writes line by line, so a day's lines never sit in memory as one text."""
    temporary = path.with_name(path.name + ".tmp")
    with (
        gzip.open(temporary, "wt", encoding="utf-8")
        if path.suffix == ".gz"
        else temporary.open("w", encoding="utf-8")
    ) as stream:
        for line in lines:
            stream.write(f"{line}\n")
    temporary.replace(path)


@dataclass(frozen=True)
class Layout:
    """Where the run keeps what, below the data directory."""

    root: Path

    @property
    def state(self) -> Path:
        return self.root / "state"

    @property
    def days(self) -> Path:
        return self.root / "days"

    @property
    def current(self) -> Path:
        return self.root / "current"

    @property
    def geo(self) -> Path:
        return self.root / "geo"

    def create(self) -> None:
        for directory in (self.state, self.days, self.current, self.geo):
            directory.mkdir(parents=True, exist_ok=True)

    def finished_days(self) -> set[date]:
        return {
            date.fromisoformat(path.stem) for path in self.days.glob("????-??-??.json")
        }

    def store_day(self, result: DayResult) -> None:
        day = result.summary.day.isoformat()
        _write_lines(self.days / f"{day}.{PEOPLE}.log.gz", result.lines(PEOPLE))
        _write_lines(self.days / f"{day}.{PROGRAMS}.log.gz", result.lines(PROGRAMS))
        write_summary(self.days / f"{day}.json", result.summary)
        with (self.state / QUEUE).open("a", encoding="utf-8") as queue:
            queue.write(f"{day}\n")

    def store_current(self, result: DayResult | None) -> None:
        _write_lines(
            self.current / f"{PEOPLE}.log", result.lines(PEOPLE) if result else []
        )
        _write_lines(
            self.current / f"{PROGRAMS}.log", result.lines(PROGRAMS) if result else []
        )
        today = self.current / "today.json"
        if result is None:
            today.unlink(missing_ok=True)
            return
        write_summary(today, result.summary)

    def summaries(self) -> dict[date, DaySummary]:
        store = {
            summary.day: summary
            for summary in map(read_summary, sorted(self.days.glob("????-??-??.json")))
        }
        today = self.current / "today.json"
        if today.is_file():
            summary = read_summary(today)
            store[summary.day] = summary
        return store

    def remove_expired(self, today: date) -> None:
        """People's files after 25 months, programs' line files after 90 days."""
        for path in self.days.iterdir():
            day = date.fromisoformat(path.name[:10])
            age = (today - day).days
            limit = PROGRAM_DAYS if f".{PROGRAMS}." in path.name else PEOPLE_DAYS
            if age > limit:
                path.unlink()


def _require_space(directory: Path, min_free_mb: int) -> None:
    free_mb = shutil.disk_usage(directory).free // (1024 * 1024)
    if free_mb < min_free_mb:
        msg = (
            f"only {free_mb} MB free below {directory}, "
            f"at least {min_free_mb} MB needed"
        )
        raise NotEnoughSpaceError(msg)


def _forget_closed_months(secrets: MonthSecrets, today: date) -> None:
    """Every day before today is closed after a run, so older months are done."""
    current = month_of(today)
    for month in secrets.months():
        if month < current:
            secrets.forget(month)
            LOG.info("forgot the secret of %s", month)


# --- pages ---------------------------------------------------------------------


def write_pages(
    www: Path,
    store: Mapping[date, DaySummary],
    now: datetime,
    titles: Mapping[str, str],
    has_geodata: bool,  # noqa: FBT001 - plain data flag, passed by keyword below
) -> None:
    dashboard = build_dashboard(store, now, titles)
    site = Site(SITE_TITLE, dashboard.tabs, now, preview=False, has_geodata=has_geodata)
    archive = www / "archiv"
    archive.mkdir(parents=True, exist_ok=True)
    for report in dashboard.reports:
        _write_text(www / f"{report.slug}.html", render_period(site, report))
    months: list[Tab] = []
    for report in dashboard.archive:
        _write_text(
            archive / f"{report.slug}.html", render_period(site, report, archived=True)
        )
        months.append(Tab(report.slug, report.heading))
    _write_text(www / "archiv.html", render_archive(site, months))


@dataclass(frozen=True)
class DayJob:
    """What processing any one day needs; one day at a time goes through it."""

    settings: Settings
    parts: Sequence[LogPart]
    secrets: MonthSecrets
    geodata: Geodata

    def process(self, day: date) -> DayResult | None:
        requests = read_day(self.parts, day, self.settings.zone)
        if not requests:
            return None
        LOG.info("read %d requests of %s", len(requests), day)
        return process_day(
            day,
            requests,
            self.secrets.for_day(day),
            self.geodata,
            self.settings.own_hosts,
        )


def _close_day(job: DayJob, layout: Layout, day: date) -> None:
    """Its own function, so the day's requests are freed before the next day."""
    result = job.process(day)
    if result is None:
        return
    layout.store_day(result)
    LOG.info("closed %s", day)


def run(
    settings: Settings, now: datetime, geodata_loader: Callable[[Path], Geodata]
) -> None:
    layout = Layout(settings.data)
    layout.create()
    _require_space(settings.data, settings.min_free_mb)
    today = now.date()
    parts = log_parts(settings.logs, settings.zone)
    geodata = geodata_loader(layout.geo)
    job = DayJob(settings, parts, MonthSecrets(layout.state), geodata)
    for day in open_days(parts, layout.finished_days(), today):
        _close_day(job, layout, day)
    layout.store_current(job.process(today))
    _forget_closed_months(job.secrets, today)
    layout.remove_expired(today)
    titles = page_titles(settings.site, SITE_NAME)
    has_geodata = geodata.countries.available
    write_pages(settings.www, layout.summaries(), now, titles, has_geodata=has_geodata)
    geodata.countries.close()
    geodata.datacenters.close()
