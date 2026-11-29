"""Opening-volume evidence shared by the ORB replay and paper runner."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from .rules import ET, Bar

BASELINE_SESSIONS = 14
OPENING_LENGTH = timedelta(minutes=5)


@dataclass(frozen=True)
class OpeningVolume:
    session: date
    volume: Decimal


def opening_volume(start: datetime, bars: Sequence[Bar]) -> OpeningVolume:
    """Sum exactly the five one-minute opening volumes."""
    expected = {start + timedelta(minutes=offset) for offset in range(5)}
    opening = [bar for bar in bars if bar.start in expected]
    if len(opening) != len(expected) or {bar.start for bar in opening} != expected:
        raise ValueError("incomplete opening volume")
    volume = Decimal(0)
    for bar in opening:
        if bar.volume is None or not bar.volume.is_finite() or bar.volume < 0:
            raise ValueError("invalid opening volume")
        volume += bar.volume
    return OpeningVolume(start.date(), volume)


@dataclass(frozen=True)
class OpeningRvol:
    feed: str
    current: OpeningVolume
    baseline: tuple[OpeningVolume, ...]

    def __post_init__(self) -> None:
        days = [sample.session for sample in self.baseline]
        if (
            len(days) != BASELINE_SESSIONS
            or days != sorted(set(days))
            or days[-1] >= self.current.session
        ):
            raise ValueError("RVOL requires 14 distinct prior sessions")
        if sum(sample.volume for sample in self.baseline) <= 0:
            raise ValueError("opening volume baseline is zero")

    @property
    def mean_baseline_volume(self) -> Decimal:
        return (
            sum((sample.volume for sample in self.baseline), Decimal(0))
            / BASELINE_SESSIONS
        )

    @property
    def ratio(self) -> Decimal:
        return self.current.volume / self.mean_baseline_volume

    def as_record(self) -> dict:
        return {
            "feed": self.feed,
            "day_opening_volume": str(self.current.volume),
            "baseline_mean_opening_volume": str(self.mean_baseline_volume),
            "baseline_opening_volumes": {
                sample.session.isoformat(): str(sample.volume)
                for sample in self.baseline
            },
            "rvol": str(self.ratio),
        }


def opening_start(session: date) -> datetime:
    return datetime.combine(session, time(9, 30), ET)
