"""Generator schedule for a power outage: a pure function of the outage start, DTEK's expected power-on and the
generator's previous run. Shared by the scheduler (builds and stores it) and the bot (renders it).

The rules, the 24 reference scenarios and a replay of real outages are in docs/research/generator_schedule.md.
A schedule is a list of segments covering [outage start, next 00:00) without gaps. Everything is in Kyiv wall-clock
time: inputs are converted to KYIV_TZ, and arithmetic between datetimes of the same tzinfo is wall-clock arithmetic.
"""

import enum
from dataclasses import dataclass
from datetime import datetime, timedelta

from src.bot.constants import KYIV_TZ

RUN_MAX = timedelta(hours=4)
RUN_EXT_MAX = timedelta(hours=4, minutes=30)  # only to reach DTEK's expected power-on or 00:00
RUN_MIN = timedelta(hours=3)  # a run is never cut shorter than this to fit the evening
LAST_RUN_MIN = timedelta(hours=1)  # the run before the night curfew, after a pause
PAUSE = timedelta(hours=1)  # every pause the schedule declares
REST_MIN = timedelta(minutes=45)  # this much rest (e.g. power back for a while) counts as a full rest
SHORT_RUN = timedelta(minutes=45)  # a previous run this short is continued instead of rested after
BLIP_GAP = timedelta(minutes=5)  # a power-on this short is no stop at all: the run just continues
GRID = timedelta(minutes=30)
MIN_GEN_RUN = timedelta(minutes=2)  # shorter GENERATOR ON periods are the grid/generator switch-over flicker


class SegmentKind(enum.StrEnum):
    work = "work"
    pause = "pause"
    night = "night"


@dataclass
class Segment:
    start: datetime
    end: datetime
    kind: SegmentKind
    conditional: bool = False  # after DTEK's expected power-on: only if power isn't back yet


def curfew_end(day: datetime) -> datetime:
    """Night curfew: no generator 00:00-06:00 Mon-Fri, 00:00-07:00 Sat-Sun."""
    midnight = day.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight + timedelta(hours=7 if day.weekday() >= 5 else 6)


def next_midnight(t: datetime) -> datetime:
    return t.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)


def floor_grid(t: datetime) -> datetime:
    return t - timedelta(minutes=t.minute % 30, seconds=t.second, microseconds=t.microsecond)


def ceil_grid(t: datetime) -> datetime:
    floored = floor_grid(t)
    return floored if floored == t else floored + GRID


def _kyiv(t: datetime | None) -> datetime | None:
    return None if t is None else t.astimezone(KYIV_TZ)


def build_schedule(
    outage_start: datetime,
    expected_power_on: datetime | None,
    last_gen_stop: datetime | None,
    prev_run: timedelta = timedelta(0),
) -> list[Segment]:
    """prev_run: how long the generator ran before last_gen_stop (continued pieces summed)."""
    outage_start, expected_power_on, last_gen_stop = map(_kyiv, (outage_start, expected_power_on, last_gen_stop))
    midnight = next_midnight(outage_start)
    head: list[Segment] = []

    t = outage_start
    carried = timedelta(0)  # runtime already done by the run we continue
    if t < curfew_end(t):
        head.append(Segment(t, curfew_end(t), SegmentKind.night))
        t = curfew_end(t)
    elif last_gen_stop is not None and t - last_gen_stop < REST_MIN:
        blip = t - last_gen_stop <= BLIP_GAP and floor_grid(t + RUN_MAX - prev_run) > t
        if prev_run <= SHORT_RUN or blip:
            carried = prev_run  # short run or a power blip: just continue that run
        else:
            # Rest up to ~1h: last stop + 1h rounded to the nearest :00/:30, i.e. the first :00/:30 >= 45 min later
            restart = ceil_grid(last_gen_stop + REST_MIN)
            if restart > t:
                head.append(Segment(t, min(restart, midnight), SegmentKind.pause))
                t = restart

    return _split_at(head + _runs(t, midnight, expected_power_on, carried), expected_power_on)


def _runs(t: datetime, midnight: datetime, expected: datetime | None, carried: timedelta) -> list[Segment]:
    """4h work / 1h pause from t until 00:00. What doesn't fit goes into a shorter last run before the curfew."""
    first_carried = carried
    runs = []
    while t < midnight:
        if midnight - t + carried <= RUN_EXT_MAX:
            runs.append([t, midnight])  # a pause right before the night curfew is useless: work until 00:00
            break
        run_end = floor_grid(t + RUN_MAX - carried)
        if expected is not None and run_end < expected <= t + RUN_EXT_MAX - carried:
            run_end = expected  # finish the outage instead of pausing right before power is back
        runs.append([t, run_end])
        t = run_end + PAUSE
        carried = timedelta(0)

    # The last run after a pause is at least 1h: end the run before it earlier, but not below 3h.
    # 13:30-17:30, 18:30-22:30, 23:30-00:00 becomes 13:30-17:30, 18:30-22:00, 23:00-00:00.
    if len(runs) >= 2 or (runs and runs[-1][1] < midnight):
        last = runs[-1] if runs[-1][1] == midnight else None
        before = runs[-2] if last else runs[-1]
        if last is None or last[1] - last[0] < LAST_RUN_MIN:
            new_end = midnight - LAST_RUN_MIN - PAUSE
            ran = new_end - before[0] + (first_carried if before is runs[0] else timedelta(0))
            if before[0] < new_end < before[1] and ran >= RUN_MIN:
                before[1] = new_end
                if last:
                    last[0] = new_end + PAUSE
                else:
                    runs.append([new_end + PAUSE, midnight])
            elif last:
                runs.pop()  # no room for a 1h last run: the generator stays off until the curfew

    segments = []
    for start, end in runs:
        if segments:
            segments.append(Segment(segments[-1].end, start, SegmentKind.pause))
        segments.append(Segment(start, end, SegmentKind.work))
    if segments and segments[-1].end < midnight:
        segments.append(Segment(segments[-1].end, midnight, SegmentKind.pause))  # no room for another run
    return segments


def _split_at(segments: list[Segment], expected: datetime | None) -> list[Segment]:
    """Cut the segment spanning DTEK's expected power-on and mark everything after it conditional."""
    if expected is None:
        return segments
    out = []
    for s in segments:
        if s.start < expected < s.end:
            out.append(Segment(s.start, expected, s.kind))
            out.append(Segment(expected, s.end, s.kind, True))
        else:
            out.append(Segment(s.start, s.end, s.kind, s.start >= expected))
    return out


def validate(
    segments: list[Segment],
    outage_start: datetime,
    expected_power_on: datetime | None,
    last_gen_stop: datetime | None,
    prev_run: timedelta = timedelta(0),
) -> list[str]:
    """Hard rules only. Returns a list of violations (empty = valid)."""
    outage_start, expected, last_gen_stop = map(_kyiv, (outage_start, expected_power_on, last_gen_stop))
    if not segments:
        return ["empty schedule"]
    errors = []
    horizon = next_midnight(outage_start)
    if segments[0].start != outage_start:
        errors.append(f"starts at {segments[0].start:%H:%M}, outage at {outage_start:%H:%M}")
    if segments[-1].end != horizon:
        errors.append(f"ends at {segments[-1].end:%H:%M}, not 00:00")
    for a, b in zip(segments, segments[1:]):
        if a.end != b.start:
            errors.append(f"gap/overlap between {a.end:%H:%M} and {b.start:%H:%M}")
    for s in segments:
        if s.end <= s.start:
            errors.append(f"empty/negative segment {s.start:%H:%M}-{s.end:%H:%M}")
        for edge in (s.start, s.end):
            if edge not in (outage_start, expected, horizon) and edge != floor_grid(edge):
                errors.append(f"{edge:%H:%M} is not on the :00/:30 grid")
        if s.kind == SegmentKind.work and s.start < curfew_end(s.start):
            errors.append(f"works during night curfew at {s.start:%H:%M}")

    # Every declared pause is 1h, except the first one (finishing the rest after a power-on) and an idle end
    pauses = [s for s in segments if s.kind == SegmentKind.pause]
    merged: list[list[datetime]] = []
    for s in pauses:  # a pause may be split at the expected power-on for display
        if merged and merged[-1][1] == s.start:
            merged[-1][1] = s.end
        else:
            merged.append([s.start, s.end])
    for start, end in merged:
        if start != outage_start and end != horizon and end - start != PAUSE:
            errors.append(f"pause {start:%H:%M}-{end:%H:%M} is not 1h")

    # Merge adjacent work segments into runs (a run may be split at the expected power-on for display)
    runs: list[list[datetime]] = []
    for s in segments:
        if s.kind != SegmentKind.work:
            continue
        if runs and runs[-1][1] == s.start:
            runs[-1][1] = s.end
        else:
            runs.append([s.start, s.end])

    # A rest < 45 min is OK only as a continuation (after a short run or a power blip: runtimes add up)
    prev_stop, accumulated = last_gen_stop, prev_run
    for i, (start, end) in enumerate(runs):
        rest = None if prev_stop is None else start - prev_stop
        total = end - start
        if rest is not None and rest < REST_MIN:
            if rest <= BLIP_GAP or accumulated <= SHORT_RUN:
                total += accumulated
            else:
                errors.append(f"rest before {start:%H:%M} is only {int(rest.total_seconds() // 60)} min")
        label = f"run {start:%H:%M}-{end:%H:%M}"
        if total > RUN_EXT_MAX:
            errors.append(f"{label} longer than 4h30")
        elif total > RUN_MAX and end not in (expected, horizon):
            errors.append(f"{label} longer than 4h and doesn't end at expected power-on or 00:00")
        if end != horizon and end != expected and total < RUN_MIN:
            errors.append(f"{label} is stopped for a pause after less than 3h")
        if end == horizon and i > 0 and total < LAST_RUN_MIN:
            errors.append(f"last {label} after a pause is shorter than 1h")
        prev_stop, accumulated = end, total
    return errors


def move_power_on(segments: list[Segment], expected_power_on: datetime | None) -> list[Segment]:
    """The same plan with the ⚡ line at a new expected power-on (None: no line). The plan itself isn't rebuilt."""
    merged: list[Segment] = []
    for s in segments:  # undo the split at the old ⚡: a plan never has two adjacent segments of one kind otherwise
        if merged and merged[-1].kind == s.kind and merged[-1].end == s.start:
            merged[-1] = Segment(merged[-1].start, s.end, s.kind)
        else:
            merged.append(Segment(s.start, s.end, s.kind))
    return _split_at(merged, _kyiv(expected_power_on))


def segments_to_json(segments: list[Segment]) -> list[dict]:
    return [
        {"start": s.start.isoformat(), "end": s.end.isoformat(), "kind": str(s.kind), "conditional": s.conditional}
        for s in segments
    ]


def segments_from_json(data: list[dict]) -> list[Segment]:
    return [
        Segment(
            datetime.fromisoformat(d["start"]).astimezone(KYIV_TZ),
            datetime.fromisoformat(d["end"]).astimezone(KYIV_TZ),
            SegmentKind(d["kind"]),
            d["conditional"],
        )
        for d in data
    ]


def _periods(changes: list[tuple[datetime, bool]], value: bool, until: datetime) -> list[tuple[datetime, datetime]]:
    """[(start, end)] periods where the status equals value; an open period ends at `until`."""
    periods, start = [], None
    for ts, v in changes:
        if v == value and start is None:
            start = ts
        elif v != value and start is not None:
            periods.append((start, ts))
            start = None
    if start is not None:
        periods.append((start, until))
    return periods


def generator_runs(
    power: list[tuple[datetime, bool]], generator: list[tuple[datetime, bool]], until: datetime
) -> list[tuple[datetime, datetime]]:
    """Real generator runs from chronological POWER and GENERATOR status changes.

    The GENERATOR Pi is on grid power too, so GENERATOR ON means "generator running" only while POWER is OFF.
    """
    runs = []
    for off_start, off_end in _periods(power, False, until):
        for on_start, on_end in _periods(generator, True, until):
            start, end = max(off_start, on_start), min(off_end, on_end)
            if end - start > MIN_GEN_RUN:
                runs.append((start, end))
    return sorted(runs)


def last_run(runs: list[tuple[datetime, datetime]]) -> tuple[datetime | None, timedelta]:
    """(last_gen_stop, prev_run): when the latest run ended and how long it ran, with continued pieces summed.

    A piece continues the previous one the same way build_schedule continues a run: after a power blip, or when
    the run so far is short and the generator rested less than 45 min.
    """
    if not runs:
        return None, timedelta(0)
    total = runs[0][1] - runs[0][0]
    for (_, prev_end), (start, end) in zip(runs, runs[1:]):
        gap = start - prev_end
        continued = gap < REST_MIN and (gap <= BLIP_GAP or total <= SHORT_RUN)
        total = (total if continued else timedelta(0)) + (end - start)
    return runs[-1][1], total


def expected_power_on(windows: list[tuple[datetime, datetime]], outage_start: datetime) -> datetime | None:
    """End of the first planned outage window (merged, see src.dtek.outage_windows) that ends after the outage start."""
    return next((end for _, end in windows if end > outage_start), None)
