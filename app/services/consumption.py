"""Consumption estimates from relay readings and calendar periods."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import re
from zoneinfo import ZoneInfo

from app.errors import APIError
from app.services.mqtt import MQTT_STALE_AFTER


CONSUMPTION_PERIODS = {"day": (24 * 60 * 60, 24), "week": (7 * 24 * 60 * 60, 7)}
CONSUMPTION_MAX_GAP = MQTT_STALE_AFTER
SAMPLE_RETENTION = timedelta(days=7, seconds=CONSUMPTION_MAX_GAP)
MAX_RATED_POWER = 25000
BILLING_TIME_ZONE = ZoneInfo("Europe/Moscow")
WATT_MILLISECONDS_PER_KWH = 3_600_000_000


def heating_state(state: dict) -> bool | None:
    heating = state.get("heating")
    if isinstance(heating, bool):
        return heating
    return False if state.get("power_off") is True else None


def consumption_interval(start: float, end: float, first: bool | None, last: bool | None) -> bool:
    return first is not None and last is not None and 0 < end - start <= CONSUMPTION_MAX_GAP


def daily_consumption(previous: tuple[float, bool | None], current: tuple[float, bool | None]):
    start, on = previous
    end, next_on = current
    if not consumption_interval(start, end, on, next_on):
        return
    while start < end:
        day = datetime.fromtimestamp(start, BILLING_TIME_ZONE).date()
        midnight = datetime.combine(day + timedelta(days=1), datetime.min.time(), BILLING_TIME_ZONE).timestamp()
        boundary = min(end, midnight)
        elapsed = round((boundary - start) * 1000)
        if elapsed > 0:
            yield day.isoformat(), elapsed, elapsed if on else 0
        start = boundary


def billing_period(month: str | None, now: datetime) -> tuple[date, date]:
    current = now.astimezone(BILLING_TIME_ZONE).date().replace(day=1)
    if month is None:
        start = current
    else:
        if not re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2])", month):
            raise APIError("month must be formatted YYYY-MM")
        try:
            start = date.fromisoformat(month + "-01")
        except ValueError as exc:
            raise APIError("month must be formatted YYYY-MM") from exc
        if start > current:
            raise APIError("month must not be in the future")
    return start, (start.replace(day=28) + timedelta(days=4)).replace(day=1)


def valid_tariff(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,6}(?:[.,][0-9]{1,4})?", value.strip()):
        raise APIError("tariff must be a nonnegative price with up to four decimal places")
    return format(Decimal(value.strip().replace(",", ".")).normalize(), "f")


def estimate_consumption(samples: list[tuple[float, bool | None]], start: int, duration: int,
                         bucket_count: int, rated_power: int) -> dict:
    bucket_seconds = duration // bucket_count
    observed = [0.0] * bucket_count
    heating = [0.0] * bucket_count
    for (stamp, on), (next_stamp, next_on) in zip(samples, samples[1:]):
        if not consumption_interval(stamp, next_stamp, on, next_on):
            continue
        begin = max(start, stamp)
        end = min(start + duration, next_stamp)
        while begin < end:
            bucket = int((begin - start) // bucket_seconds)
            boundary = min(end, start + (bucket + 1) * bucket_seconds)
            seconds = boundary - begin
            observed[bucket] += seconds
            if on:
                heating[bucket] += seconds
            begin = boundary
    covered = sum(observed)
    running = sum(heating)
    return {"observed_seconds": round(covered), "period_seconds": duration,
            "average_w": round(rated_power * running / covered) if covered else None,
            "energy_kwh": round(rated_power * running / 3600000, 4) if covered else None,
            "series": [
                {"start": datetime.fromtimestamp(start + i * bucket_seconds, timezone.utc).isoformat(),
                 "average_w": round(rated_power * heating[i] / seconds) if seconds else None}
                for i, seconds in enumerate(observed)
            ]}
