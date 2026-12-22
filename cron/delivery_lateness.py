"""How late a cron fire is, so a catch-up is never read as an on-time run.

A job that fires four hours after its slot delivered text identical to an on-time one: the
record said ``ok``, the chat got a briefing, and nothing said it was four hours stale. A reader
cannot tell 11:00 from 07:00 unless the delivery says so, so this module turns the dispatch
slot into words both the chat text and the job's own script can carry.

The slot comes from the run, never from the job's "latest" stamp: ``_scheduled_instant`` is the
dispatch snapshot, and the execution ledger row is the durable copy of it. A manual run
(``hermes cron run``) carries no slot, so it is never late -- it was not scheduled at all.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone, UTC
from typing import Any, Optional

# Below this a fire is on time: a busy ticker slips a few minutes, and a briefing that starts
# at 07:01 is a 7am briefing. The line is where "late" starts to change what he does.
LATE_THRESHOLD_SECONDS = 15 * 60

logger = logging.getLogger(__name__)


def _aware(value: Any) -> Optional[datetime]:
    """An aware datetime from an ISO string or datetime, else ``None``."""
    if isinstance(value, datetime):
        moment = value
    elif value:
        try:
            moment = datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            return None
    else:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def scheduled_instant_for_run(job: dict) -> Optional[datetime]:
    """The slot this fire belongs to, or ``None`` when it belongs to no slot (a manual run)."""
    instant = _aware(job.get("_scheduled_instant"))
    if instant is not None:
        return instant
    execution_id = str(job.get("execution_id") or "")
    if not execution_id:
        return None
    try:
        from cron.executions import get_execution

        row = get_execution(execution_id) or {}
    except Exception:  # a ledger read must never fail a delivery
        logger.debug("cron: execution row unreadable for lateness", exc_info=True)
        return None
    return _aware(row.get("scheduled_instant"))


def late_seconds(job: dict, now: Optional[datetime] = None) -> float:
    """Seconds between this fire's slot and now (0.0 when it has no slot or is early)."""
    instant = scheduled_instant_for_run(job)
    if instant is None:
        return 0.0
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return max(0.0, (moment - instant).total_seconds())


def human_gap(seconds: float) -> str:
    """``45m``, ``4h``, ``4h 2m`` -- the shortest form that still says how far off it is."""
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}m" if minutes else f"{hours}h"


def _clock(moment: datetime, job: dict) -> str:
    """``07:00`` in the job's own zone, so a pinned job's slot reads in the zone it was set in."""
    try:
        from cron.jobs_time import zone_for_job

        zone = zone_for_job(job)
        if zone is not None:
            moment = moment.astimezone(zone)
    except Exception:  # zone resolution is cosmetic; never fail a delivery over it
        logger.debug("cron: zone lookup failed for lateness note", exc_info=True)
    return moment.strftime("%H:%M")


def late_delivery_note(job: dict, now: Optional[datetime] = None) -> str:
    """One line saying the delivery is late, or ``""`` when it fired within tolerance."""
    seconds = late_seconds(job, now)
    if seconds < LATE_THRESHOLD_SECONDS:
        return ""
    instant = scheduled_instant_for_run(job)
    if instant is None:  # pragma: no cover - late_seconds already returned 0.0
        return ""
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return (
        f"⏰ Late: this ran {human_gap(seconds)} after its {_clock(instant, job)} slot "
        f"(delivered {_clock(moment, job)})."
    )


def late_script_env(job: dict, now: Optional[datetime] = None) -> dict[str, str]:
    """Env the job's own script reads to say the same thing out loud.

    The chat text is one delivery; for a voice job the call is the delivery he actually hears,
    so the numbers travel into the script too instead of living only in the runner's copy.
    """
    instant = scheduled_instant_for_run(job)
    if instant is None:
        return {}
    seconds = late_seconds(job, now)
    return {
        "HERMES_CRON_SCHEDULED_AT": instant.isoformat(),
        "HERMES_CRON_LATE_SECONDS": str(int(seconds)),
    }
