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
REST_PREF = timedelta(hours=1)
REST_MIN = timedelta(minutes=45)
SHORT_RUN = timedelta(minutes=45)  # a previous run this short is continued instead of rested after
SHORT_PAUSE = timedelta(minutes=30)  # allowed when the next run then reaches the ⚡ time or 00:00
BLIP_GAP = timedelta(minutes=5)  # a power-on this short is no stop at all: the run just continues
GRID = timedelta(minutes=30)
EVENING_RUN_START = timedelta(hours=20)  # the best evening slot is 20:00-00:00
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
    elif last_gen_stop is not None and t - last_gen_stop < REST_PREF:
        blip = t - last_gen_stop <= BLIP_GAP and floor_grid(t + RUN_MAX - prev_run) > t
        if prev_run <= SHORT_RUN or blip:
            carried = prev_run  # short run or a power blip: just continue that run
        else:
            # Real stops are a few minutes past the grid (12:02), so "+1h rounded up" would rest ~1.5h
            restart = ceil_grid(last_gen_stop + REST_MIN)
            if restart > t:
                head.append(Segment(t, min(restart, midnight), SegmentKind.pause))
                t = restart

    segments = head + _runs(t, midnight, expected_power_on, carried)
    if _bad_ending(segments):
        segments = _split_evening(segments, expected_power_on, midnight, t, carried)
    return _split_at(segments, expected_power_on)


def _runs(t: datetime, midnight: datetime, expected: datetime | None, carried: timedelta) -> list[Segment]:
    """Greedy: 4h work / 1h pause from t until 00:00, with the short-pause and extension exceptions."""
    segments = []
    evening = midnight - timedelta(days=1) + EVENING_RUN_START
    while t < midnight:
        run_end = floor_grid(t + RUN_MAX - carried)
        if expected is not None and run_end < expected <= t + RUN_EXT_MAX - carried:
            run_end = expected  # finish the outage instead of pausing right before power is back
        if run_end < midnight <= run_end + REST_PREF and midnight - t + carried <= RUN_EXT_MAX:
            run_end = midnight  # a pause right before the night curfew is useless: work until 00:00
        run_end = min(run_end, midnight)
        segments.append(Segment(t, run_end, SegmentKind.work))
        t = run_end
        carried = timedelta(0)
        if t >= midnight:
            break
        pause = REST_PREF
        if expected is not None and t < expected < midnight and SHORT_PAUSE < expected - t < 2 * REST_PREF:
            pause = SHORT_PAUSE  # a 1h pause would leave < 1h of work before power is expected back
        if evening - REST_PREF < t <= evening - SHORT_PAUSE:
            pause = evening - t  # a short pause buys the full 20:00-00:00 evening
        pause_end = min(t + pause, midnight)
        segments.append(Segment(t, pause_end, SegmentKind.pause))
        t = pause_end
    return segments


def _split_evening(
    segments: list[Segment],
    expected: datetime | None,
    midnight: datetime,
    first_start: datetime,
    carried: timedelta,
) -> list[Segment]:
    """Re-plan the last run until 00:00 as two runs with a 30-min pause in the middle (no pause before the curfew)."""
    i = max(i for i, s in enumerate(segments) if s.kind == SegmentKind.work and s.end - s.start >= timedelta(hours=1))
    start = segments[i].start
    middle = floor_grid(start + (midnight - start - SHORT_PAUSE) / 2 + GRID / 2)  # rounded to the nearest :00/:30
    if expected is not None and start < expected < midnight:
        middle = max(middle, expected)  # the plan until the ⚡ time stays as it is
    limit = RUN_MAX - (carried if start == first_start else timedelta(0))
    if not (start < middle and middle - start <= limit and midnight - middle - SHORT_PAUSE <= RUN_EXT_MAX):
        return segments
    return segments[:i] + [
        Segment(start, middle, SegmentKind.work),
        Segment(middle, middle + SHORT_PAUSE, SegmentKind.pause),
        Segment(middle + SHORT_PAUSE, midnight, SegmentKind.work),
    ]


def _bad_ending(segments: list[Segment]) -> bool:
    """Ends with a pause, or with a < 1h run right after a pause."""
    if not segments or segments[-1].kind == SegmentKind.night:
        return False
    last = segments[-1]
    if last.kind == SegmentKind.pause:
        return True
    return last.end - last.start < timedelta(hours=1) and len(segments) > 1 and segments[-2].kind == SegmentKind.pause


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

    # Merge adjacent work segments into runs (a run may be split at the expected power-on for display)
    runs: list[list[datetime]] = []
    for s in segments:
        if s.kind != SegmentKind.work:
            continue
        if runs and runs[-1][1] == s.start:
            runs[-1][1] = s.end
        else:
            runs.append([s.start, s.end])

    # A rest < 45 min is OK as a continuation (after a short run or a power blip: runtimes add up),
    # or as a 30-min pause when the next run reaches the ⚡ time or 00:00 (then it's a fresh run)
    prev_stop, accumulated = last_gen_stop, prev_run
    for start, end in runs:
        rest = None if prev_stop is None else start - prev_stop
        total = end - start
        if rest is not None and rest < REST_MIN and (rest <= BLIP_GAP or accumulated <= SHORT_RUN):
            total += accumulated
        elif rest is not None and rest < REST_MIN:
            reaches = end == horizon or (expected is not None and start < expected <= end)
            if rest < SHORT_PAUSE or not reaches:
                errors.append(f"rest before {start:%H:%M} is only {int(rest.total_seconds() // 60)} min")
        label = f"run {start:%H:%M}-{end:%H:%M}"
        if total > RUN_EXT_MAX:
            errors.append(f"{label} longer than 4h30")
        elif total > RUN_MAX and end not in (expected, horizon):
            errors.append(f"{label} longer than 4h and doesn't end at expected power-on or 00:00")
        prev_stop, accumulated = end, total
    return errors


def splice(old: list[Segment], new: list[Segment]) -> list[Segment]:
    """The old plan until the new one starts, then the new one. A run or pause going on across the switch stays one row.

    An old plan for an earlier day (its 00:00 horizon has passed) is dropped.
    """
    start = new[0].start
    if not old or old[-1].end <= start:
        return new
    past = [Segment(s.start, min(s.end, start), s.kind) for s in old if s.start < start]
    if past and past[-1].kind == new[0].kind:
        return past[:-1] + [Segment(past[-1].start, new[0].end, new[0].kind, new[0].conditional)] + new[1:]
    return past + new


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
    the run so far is short and the generator rested less than 1h.
    """
    if not runs:
        return None, timedelta(0)
    total = runs[0][1] - runs[0][0]
    for (_, prev_end), (start, end) in zip(runs, runs[1:]):
        gap = start - prev_end
        continued = gap < REST_PREF and (gap <= BLIP_GAP or total <= SHORT_RUN)
        total = (total if continued else timedelta(0)) + (end - start)
    return runs[-1][1], total


def expected_power_on(windows: list[tuple[datetime, datetime]], outage_start: datetime) -> datetime | None:
    """End of the first planned outage window (merged, see src.dtek.outage_windows) that ends after the outage start."""
    return next((end for _, end in windows if end > outage_start), None)
