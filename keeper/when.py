"""Turn human time phrases into timer specs, and compute when a timer fires next.

    in 20m | in 2h 30m       -> one-shot, relative
    at 2026-12-05 09:00      -> one-shot, absolute (local time)
    every 15m | every 1d     -> recurring interval
    daily 09:00              -> recurring, shorthand for cron "0 9 * * *"
    cron 0 9 * * 1-5         -> recurring, 5-field cron (minute hour day month weekday)

Kept to the standard library on purpose: the cron matcher is ~40 lines and easy to read on a slide.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta

UNITS = {"s": 1, "sec": 1, "m": 60, "min": 60, "h": 3600, "hr": 3600, "d": 86400, "day": 86400, "w": 604800}
DURATION = re.compile(r"(\d+(?:\.\d+)?)\s*(s|sec|m|min|h|hr|d|day|w)s?\b", re.I)


def parse_duration(text: str) -> float:
    parts = DURATION.findall(text)
    if not parts:
        raise ValueError(f"no duration in {text!r} (try 20m, 2h, 1d)")
    return sum(float(n) * UNITS[u.lower()] for n, u in parts)


@dataclass
class Spec:
    kind: str   # "at" | "every" | "cron"
    spec: str   # epoch seconds, interval seconds, or a cron expression


def parse_when(text: str, now: float) -> Spec:
    t = text.strip()
    low = t.lower()
    if low.startswith("in "):
        return Spec("at", str(now + parse_duration(t[3:])))
    if low.startswith("at "):
        stamp = datetime.fromisoformat(t[3:].strip())
        return Spec("at", str(stamp.timestamp()))
    if low.startswith("every "):
        seconds = parse_duration(t[6:])
        if seconds < 10:
            raise ValueError("intervals under 10 seconds are not allowed")
        return Spec("every", str(seconds))
    if low.startswith("daily "):
        hh, mm = t[6:].strip().split(":")
        return Spec("cron", f"{int(mm)} {int(hh)} * * *")
    if low.startswith("cron "):
        expr = t[5:].strip()
        Cron(expr)  # validate now, fail early
        return Spec("cron", expr)
    raise ValueError(f"can't read {text!r}: use 'in 20m', 'at 2026-12-05 09:00', 'every 1h', 'daily 09:00' or 'cron 0 9 * * *'")


def next_run(kind: str, spec: str, after: float) -> float | None:
    """When should a timer of this kind fire next, strictly after `after`? None = never again."""
    if kind == "at":
        return None
    if kind == "every":
        return after + float(spec)
    if kind == "cron":
        return Cron(spec).next_after(after)
    raise ValueError(kind)


class Cron:
    """Five fields: minute hour day-of-month month day-of-week (0 or 7 = Sunday). Supports * , - /."""
    RANGES = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)]

    def __init__(self, expr: str):
        fields = expr.split()
        if len(fields) != 5:
            raise ValueError(f"cron needs 5 fields, got {expr!r}")
        self.expr = expr
        self.sets = [self._field(f, lo, hi) for f, (lo, hi) in zip(fields, self.RANGES)]
        if 7 in self.sets[4]:
            self.sets[4].add(0)
        self.any_dom, self.any_dow = fields[2] == "*", fields[4] == "*"

    @staticmethod
    def _field(text: str, lo: int, hi: int) -> set[int]:
        out: set[int] = set()
        for part in text.split(","):
            step = 1
            if "/" in part:
                part, s = part.split("/")
                step = int(s)
            if part == "*":
                a, b = lo, hi
            elif "-" in part:
                a, b = map(int, part.split("-"))
            else:
                a = b = int(part)
            if a < lo or b > hi or a > b:
                raise ValueError(f"cron value {part!r} outside {lo}-{hi}")
            out.update(range(a, b + 1, step))
        return out

    def _day_ok(self, d: datetime) -> bool:
        dom = d.day in self.sets[2]
        dow = (d.isoweekday() % 7) in self.sets[4]
        if self.any_dom or self.any_dow:      # classic cron: if either is restricted, that one decides
            return dom and dow
        return dom or dow                     # both restricted: either may match

    def next_after(self, after: float) -> float:
        t = datetime.fromtimestamp(after).replace(second=0, microsecond=0) + timedelta(minutes=1)
        limit = t + timedelta(days=366 * 5)
        while t < limit:
            if t.month not in self.sets[3] or not self._day_ok(t):
                t = (t + timedelta(days=1)).replace(hour=0, minute=0)
                continue
            if t.hour not in self.sets[1]:
                t = (t + timedelta(hours=1)).replace(minute=0)
                continue
            if t.minute not in self.sets[0]:
                t += timedelta(minutes=1)
                continue
            return t.timestamp()
        raise ValueError(f"cron {self.expr!r} never fires")


def describe(ts: float | None) -> str:
    return "never" if ts is None else datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
