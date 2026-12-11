import asyncio
from datetime import date, datetime, time, timedelta
from typing import NamedTuple

import httpx

from src.bot.constants import KYIV_TZ
from src.logger.main import logger

# dtek-oem.com.ua answers every non-browser client with an Incapsula challenge, so we read public mirrors that scrape
# it with headless browsers. All mirrors are fetched each time and the one with the newest DTEK update wins.
OUTAGE_DATA_UA_URL = "https://raw.githubusercontent.com/uapowerguardkit/outage-data-ua/main/data/odesa.json"
MRKAKTUZ_URL = "https://raw.githubusercontent.com/mrkaktuz/outages-data/data/dtek-oem.json"
KOLY_URL = "https://vkardin.github.io/koly/v1/regions/odesa.json"
SVITLOBOT_URL = "https://raw.githubusercontent.com/Svitlobot-official/timetables/main/odesa/{group}.json"
GROUPS = [f"{queue}.{sub}" for queue in range(1, 7) for sub in (1, 2)]
# DTEK's own "last updated" format, shown to users.
SITE_UPDATED_FORMAT = "%d.%m.%Y %H:%M"
# Hour keys are "1".."24" (1 = 00-01). Each value is yes | no | first | second (first/second = off for that half hour).
OFF_HALVES = {"yes": (False, False), "no": (True, True), "first": (True, False), "second": (False, True)}
HOUR_BY_OFF_HALVES = {halves: value for value, halves in OFF_HALVES.items()}
# Svitlobot hour slots: 0 = on, 1 = off, 2 = off first half, 3 = off second half.
SVITLOBOT_SLOTS = ("yes", "no", "first", "second")


class ParsedSchedule(NamedTuple):
    group_code: str
    day: date
    hours: dict[str, str]
    site_updated: str


async def fetch_schedules() -> list[ParsedSchedule]:
    """Returns every group for every day the freshest mirror publishes. Raises if every mirror is unusable."""
    mirrors = {
        "outage-data-ua": _from_outage_data_ua,
        "mrkaktuz": _from_mrkaktuz,
        "koly": _from_koly,
        "svitlobot": _from_svitlobot,
    }
    async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
        results = await asyncio.gather(*(fetch(client) for fetch in mirrors.values()), return_exceptions=True)

    usable = {}
    for name, result in zip(mirrors, results):
        if isinstance(result, Exception):
            logger.warning(f"DTEK mirror {name} failed: {result!r}")
        else:
            usable[name] = result
    if not usable:
        raise RuntimeError(f"All DTEK mirrors failed: {list(mirrors)}")

    name = max(usable, key=lambda n: min(datetime.strptime(s.site_updated, SITE_UPDATED_FORMAT) for s in usable[n]))
    logger.debug(f"DTEK schedules taken from {name} (site updated {usable[name][0].site_updated})")
    return usable[name]


async def _get_json(client: httpx.AsyncClient, url: str) -> dict:
    resp = await client.get(url)
    resp.raise_for_status()
    return resp.json()


async def _from_outage_data_ua(client: httpx.AsyncClient) -> list[ParsedSchedule]:
    """DTEK's own `fact` object, unchanged."""
    return _parse_fact((await _get_json(client, OUTAGE_DATA_UA_URL))["fact"])


async def _from_mrkaktuz(client: httpx.AsyncClient) -> list[ParsedSchedule]:
    """DTEK's own `fact` object under `raw`."""
    return _parse_fact((await _get_json(client, MRKAKTUZ_URL))["raw"]["fact"])


async def _from_koly(client: httpx.AsyncClient) -> list[ParsedSchedule]:
    """Per day, every group's outage intervals as "HH:MM" pairs."""
    data = await _get_json(client, KOLY_URL)
    site_updated = _site_updated_from_iso(data["updatedAt"])
    return _validated(
        [
            ParsedSchedule(group, date.fromisoformat(day["date"]), _hours_from_intervals(intervals), site_updated)
            for day in data["days"]
            for group, intervals in day["groups"].items()
        ]
    )


async def _from_svitlobot(client: httpx.AsyncClient) -> list[ParsedSchedule]:
    """One file per group with the current week; days without a published schedule have `slots: null`."""
    files = await asyncio.gather(*(_get_json(client, SVITLOBOT_URL.format(group=group)) for group in GROUPS))
    return _validated(
        [
            ParsedSchedule(
                data["group"],
                date.fromisoformat(day["date"]),
                {str(h): SVITLOBOT_SLOTS[slot] for h, slot in enumerate(day["slots"], start=1)},
                _site_updated_from_iso(data["source_updated_at"]),
            )
            for data in files
            for day in data["days"]
            if day["slots"] is not None
        ]
    )


def _parse_fact(fact: dict) -> list[ParsedSchedule]:
    parsed = []
    for day_ts, groups in fact["data"].items():
        day = datetime.fromtimestamp(int(day_ts), KYIV_TZ).date()
        for key, hours in groups.items():
            if key.startswith("GPV"):
                parsed.append(ParsedSchedule(key.removeprefix("GPV"), day, hours, fact["update"]))
    return _validated(parsed)


def _validated(parsed: list[ParsedSchedule]) -> list[ParsedSchedule]:
    for s in parsed:
        if set(s.hours) != {str(h) for h in range(1, 25)} or not set(s.hours.values()) <= OFF_HALVES.keys():
            raise ValueError(f"Unexpected DTEK hours format for {s.group_code} on {s.day}: {s.hours!r}")
    if not parsed:
        raise ValueError("DTEK mirror contained no group schedules")
    return parsed


def _hours_from_intervals(intervals: list[dict]) -> dict[str, str]:
    slots = [False] * 48  # half-hour slots
    for interval in intervals:
        if interval["type"] != "off":
            raise ValueError(f"Unexpected interval type: {interval!r}")
        for slot in range(_slot(interval["from"]), _slot(interval["to"])):
            slots[slot] = True
    return {str(h): HOUR_BY_OFF_HALVES[(slots[2 * h - 2], slots[2 * h - 1])] for h in range(1, 25)}


def _slot(hhmm: str) -> int:
    hour, minute = map(int, hhmm.split(":"))
    if minute not in (0, 30):
        raise ValueError(f"Interval boundary is not on a half hour: {hhmm!r}")
    return hour * 2 + minute // 30


def _site_updated_from_iso(value: str) -> str:
    return datetime.fromisoformat(value).astimezone(KYIV_TZ).strftime(SITE_UPDATED_FORMAT)


def off_slots(hours: dict[str, str]) -> list[bool]:
    """48 half-hour slots of the day; True = outage."""
    return [off for h in range(1, 25) for off in OFF_HALVES[hours[str(h)]]]


def outage_intervals(hours: dict[str, str]) -> list[tuple[str, str]]:
    """Merge half-hour outage slots into ("HH:MM", "HH:MM") intervals."""
    slots = off_slots(hours)

    intervals = []
    start = None
    for i, off in enumerate(slots + [False]):
        if off and start is None:
            start = i
        elif not off and start is not None:
            intervals.append((_fmt(start), _fmt(i)))
            start = None
    return intervals


def outage_windows(hours_by_day: dict[date, dict[str, str]]) -> list[tuple[datetime, datetime]]:
    """Merge outage slots of several days into Kyiv-time windows; back-to-back days join, so a window can cross 00:00."""
    windows = []
    for day in sorted(hours_by_day):
        midnight = datetime.combine(day, time(), KYIV_TZ)
        for i, off in enumerate(off_slots(hours_by_day[day])):
            if not off:
                continue
            start = midnight + timedelta(minutes=30 * i)
            if windows and windows[-1][1] == start:
                windows[-1] = (windows[-1][0], start + timedelta(minutes=30))
            else:
                windows.append((start, start + timedelta(minutes=30)))
    return windows


def _fmt(slot: int) -> str:
    return f"{slot // 2:02d}:{slot % 2 * 30:02d}"
