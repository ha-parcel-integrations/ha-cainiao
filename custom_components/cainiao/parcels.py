"""Canonical parcel shape, status mapping and list helpers.

Everything in this module is a **pure function** — no I/O, no Home Assistant
objects beyond the config entry's options. That is deliberate: it keeps the
carrier-specific mapping (which you rewrite per carrier) apart from the
coordinator (which is nearly identical everywhere), and it makes the mapping
trivially unit-testable without spinning up HA.

The Cainiao-specific parts are :data:`_ACTION_MAP`, :func:`build_history`,
:func:`handoff_number` and :func:`normalize_parcel`. Everything else — the
timestamp parsing, the sort contract, the delivered filter, the one-shot
warning for unmapped statuses — is suite-wide machinery, kept identical across
carriers on purpose.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, date, datetime, time, timedelta, timezone, tzinfo
import logging
import re
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.util import dt as dt_util

from .const import (
    CONF_DELIVERED_FILTER_AMOUNT,
    CONF_DELIVERED_FILTER_TYPE,
    DEFAULT_DELIVERED_FILTER_AMOUNT,
    DEFAULT_DELIVERED_FILTER_TYPE,
    HISTORY_MAX_EVENTS,
    TRACKING_URL,
    ParcelStatus,
)

_LOGGER = logging.getLogger(__name__)

# Where users report a status we do not map yet. Rewritten by the bootstrap
# script; it must point at the carrier's own repo so the log line is
# copy-pasteable straight into a new issue.
#
# The ``?template=`` parameter matters: without it the link opens a blank form,
# and the report comes back missing the version and the log line we need.
NEW_ISSUE_URL = (
    "https://github.com/ha-parcel-integrations/ha-cainiao/issues/new"
    "?template=unrecognised_status.yml"
)

# Cainiao's per-event ``actionCode`` → canonical ParcelStatus.
#
# **This is the map that matters.** Cainiao's parcel-level ``status`` token is a
# short summary whose vocabulary is not established; the ``actionCode`` on each
# timeline entry is a rich, stable code, and the newest entry's code describes
# the parcel just as well. So both the parcel status and the history entries map
# through this one table.
#
# The vocabulary below is cross-checked against two independently maintained
# third-party trackers that call this same endpoint. It is not guesswork — but
# it is also not exhaustive, and an unrecognised code still surfaces as
# ``unknown`` plus a one-shot warning so the map keeps growing from real
# reports.
#
# Grouped by the leg of the journey the code belongs to.
_ACTION_MAP: dict[str, ParcelStatus] = {
    # Seller side: order accepted, packed, waiting to ship.
    "GWMS_ACCEPT": ParcelStatus.REGISTERED,
    "GWMS_PACKAGE": ParcelStatus.REGISTERED,
    "PRE_READY_TO_SHIP": ParcelStatus.REGISTERED,
    # Consignment created — the seller has booked the shipment with the
    # carrier network, same lifecycle stage as the GWMS_* codes above.
    "CONSIGN": ParcelStatus.REGISTERED,
    # Warehouse and origin-country sorting.
    "CW_INBOUND": ParcelStatus.IN_TRANSIT,
    "CW_OUTBOUND": ParcelStatus.IN_TRANSIT,
    "CW_COMMON_PROCESSING1": ParcelStatus.IN_TRANSIT,
    "PU_PICKUP_SUCCESS": ParcelStatus.IN_TRANSIT,
    "GWMS_OUTBOUND": ParcelStatus.IN_TRANSIT,
    "SC_INBOUND_SUCCESS": ParcelStatus.IN_TRANSIT,
    "SC_OUTBOUND_SUCCESS": ParcelStatus.IN_TRANSIT,
    "SC_TRANS_INBOUND_SUCCESS": ParcelStatus.IN_TRANSIT,
    "SC_TRANS_OUTBOUND_SUCCESS": ParcelStatus.IN_TRANSIT,
    # Export customs.
    "CC_EX_START": ParcelStatus.IN_TRANSIT,
    "CC_EX_SUCCESS": ParcelStatus.IN_TRANSIT,
    # Line haul — the flight or truck between countries.
    "LH_HO_IN_SUCCESS": ParcelStatus.IN_TRANSIT,
    "LH_HO_AIRLINE": ParcelStatus.IN_TRANSIT,
    "LH_DEPART": ParcelStatus.IN_TRANSIT,
    "LH_ARRIVE": ParcelStatus.IN_TRANSIT,
    "LH_POST_COLLECTION": ParcelStatus.IN_TRANSIT,
    "COMMON_INTRANSIT": ParcelStatus.IN_TRANSIT,
    # Transit depot hops — same leg as line haul, different code family.
    "TD_TRANS_DEPART": ParcelStatus.IN_TRANSIT,
    "TD_TRANS_ARRIVE": ParcelStatus.IN_TRANSIT,
    "TD_TRANS_ARRIVE_C": ParcelStatus.IN_TRANSIT,
    "TD_TRANSWH_OUTBOUND": ParcelStatus.IN_TRANSIT,
    "TD_TRANS_DEPART_C": ParcelStatus.IN_TRANSIT,
    # At the local delivery company, waiting to move to the final office.
    "TD_TRANS_ARRIVE_DCP": ParcelStatus.IN_TRANSIT,
    # Import customs in the destination country.
    "CC_HO_IN_SUCCESS": ParcelStatus.IN_TRANSIT,
    "CC_IM_START": ParcelStatus.IN_TRANSIT,
    "CC_IM_SUCCESS": ParcelStatus.IN_TRANSIT,
    "CC_HO_OUT_SUCCESS": ParcelStatus.IN_TRANSIT,
    # A failed or excepted customs clearance — same FAILURE/EXCEPTION suffix
    # already mapped to PROBLEM below (GTMS_STA_SIGN_FAILURE, EXCEPTION), so
    # these get the same treatment rather than being silently swallowed into
    # IN_TRANSIT.
    "CC_IM_FAILURE": ParcelStatus.PROBLEM,
    "CC_IM_EXCEPTION": ParcelStatus.PROBLEM,
    # Handed to the local carrier for the last leg.
    "GTMS_ACCEPT": ParcelStatus.IN_TRANSIT,
    "GTMS_SC_ARRIVE": ParcelStatus.IN_TRANSIT,
    "GTMS_SC_DEPART": ParcelStatus.IN_TRANSIT,
    "GTMS_OE_DEPART": ParcelStatus.IN_TRANSIT,
    "GTMS_DO_DEPART": ParcelStatus.OUT_FOR_DELIVERY,
    "LAST_MILE_ASN_NOTIFY": ParcelStatus.IN_TRANSIT,
    # Waiting at a pickup point. ``GTMS_STA_SIGNED`` is the station signing for
    # the parcel, not the recipient — it means "ready to collect", not
    # "delivered", and mapping it to DELIVERED would fire the delivered event
    # while the parcel is still in a locker.
    "GSTA_INFORM_BUYER": ParcelStatus.AT_PICKUP_POINT,
    "GTMS_WAIT_SELF_PICK": ParcelStatus.AT_PICKUP_POINT,
    "GTMS_STA_SIGNED": ParcelStatus.AT_PICKUP_POINT,
    # Terminal states.
    "GTMS_SIGNED": ParcelStatus.DELIVERED,
    "GTMS_STA_SIGN_FAILURE": ParcelStatus.PROBLEM,
    "EXCEPTION": ParcelStatus.PROBLEM,
}

# A tracking number embedded in Cainiao's ``realMailNo`` display string, which
# reads like "PostNL 3SDFC0123456789". Match a whole upper-case alphanumeric
# token of 8-30 characters that contains at least one digit — the digit
# requirement is what skips the carrier name sitting next to it.
_EMBEDDED_NUMBER_RE = re.compile(
    r"(?<![A-Z0-9])(?=[A-Z0-9]*[0-9])[A-Z0-9]{8,30}(?![A-Z0-9])"
)

# Status codes we have already warned about, so each unmapped one is logged
# only once per HA session instead of on every poll.
_unmapped_statuses_logged: set[str] = set()


def _warn_unmapped_action(code: str) -> None:
    """Log an unmapped action code once, with a copy-paste issue link."""
    if code in _unmapped_statuses_logged:
        return
    _unmapped_statuses_logged.add(code)
    _LOGGER.warning(
        "Unrecognised Cainiao action code — help us map it. Open an issue "
        "and paste this line: %s\n  actionCode=%s → reported as 'unknown'",
        NEW_ISSUE_URL,
        code,
    )


def _lookup(code: str | None) -> ParcelStatus | None:
    """Look an action code up in :data:`_ACTION_MAP`, warning once if unknown.

    Case- and whitespace-insensitive: Cainiao reports these upper-case, but
    matching loosely costs nothing and avoids reporting ``unknown`` over a
    formatting difference.
    """
    if not code:
        return None
    mapped = _ACTION_MAP.get(code.strip().upper())
    if mapped is None:
        _warn_unmapped_action(code)
    return mapped


def map_parcel_status(raw: dict) -> ParcelStatus:
    """Map a parcel to a canonical :class:`ParcelStatus`.

    Derived from the **newest timeline entry's** ``actionCode`` rather than from
    the parcel-level ``status`` token: the action codes are a known, specific
    vocabulary, while the summary token's is not. ``latestTrace`` is what
    Cainiao itself presents as the current state; the last ``detailList`` entry
    is the fallback for payloads that omit it.

    A parcel with no events at all — the normal state for days after ordering —
    reports ``unknown`` silently.
    """
    latest = raw.get("latestTrace")
    if isinstance(latest, dict) and latest.get("actionCode"):
        return _lookup(latest.get("actionCode")) or ParcelStatus.UNKNOWN

    events = [e for e in (raw.get("detailList") or []) if isinstance(e, dict)]
    if events:
        newest = max(
            events,
            key=lambda e: parse_iso(event_time(e)) or datetime.min.replace(tzinfo=UTC),
        )
        return _lookup(newest.get("actionCode")) or ParcelStatus.UNKNOWN
    return ParcelStatus.UNKNOWN


def map_event_status(code: str | None) -> ParcelStatus | None:
    """Map a history entry's action code to a canonical status, or ``None``.

    Unmapped codes keep ``status: null`` on the history entry rather than
    ``unknown``, so a consumer can tell "no mapping" from "mapped to unknown".
    """
    return _lookup(code)


def parse_iso(value: str | None) -> datetime | None:
    """Parse an ISO 8601 string to an aware datetime, or ``None`` on failure.

    Naive values are treated as UTC so a list always sorts without crashing on
    a mixed set.
    """
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def to_iso_timestamp(value: Any) -> str | None:
    """Return an ISO 8601 string for an API timestamp field.

    Numbers are treated as **epoch milliseconds** — the common case for the
    consumer APIs in this suite. Strings pass through untouched; their
    consumers are guarded by :func:`parse_iso`. Adjust the numeric branch if
    your carrier stamps in seconds.
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value / 1000, tz=UTC).isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    return str(value)


_ZONE_RE = re.compile(
    r"^(?:GMT|UTC)\s*(?:([+-])(\d{1,2})(?::?(\d{2}))?)?$", re.IGNORECASE
)
_unparsed_zones_logged: set[str] = set()


def _zone(value: Any) -> tzinfo | None:
    """Parse Cainiao's ``timeZone`` (``GMT+0``, ``GMT+8``, ``GMT+0800``, ``GMT+08:00``)."""
    match = _ZONE_RE.match(str(value).strip()) if value else None
    if match is None:
        return None
    sign, hours, minutes = match.groups()
    if sign is None:
        return UTC
    offset = timedelta(hours=int(hours), minutes=int(minutes or 0))
    return timezone(-offset if sign == "-" else offset)


def _warn_unparsed_zone(value: Any) -> None:
    key = str(value)
    if key in _unparsed_zones_logged:
        return
    _unparsed_zones_logged.add(key)
    _LOGGER.warning(
        "Unrecognised Cainiao time zone — help us parse it. Open an issue and "
        "paste this line: %s\n  timeZone=%r → falling back to the epoch time, "
        "which can be hours off",
        NEW_ISSUE_URL,
        value,
    )


def event_time(event: dict) -> str | None:
    """Return an event's moment as an ISO 8601 UTC string.

    ``timeStr`` in ``timeZone`` is the event's true local time. The ``time``
    epoch is that same wall clock read as GMT+8 whatever the zone, so it is
    only right for events stamped in China; it is the fallback when the pair
    is missing or the zone cannot be read.
    """
    local, zone_value = event.get("timeStr"), event.get("timeZone")
    if local and zone_value:
        zone = _zone(zone_value)
        if zone is None:
            _warn_unparsed_zone(zone_value)
        else:
            try:
                naive = datetime.strptime(str(local).strip(), "%Y-%m-%d %H:%M:%S")
            except ValueError:
                pass
            else:
                return naive.replace(tzinfo=zone).astimezone(UTC).isoformat()
    return to_iso_timestamp(event.get("time") or local)


def build_history(
    events: list | None, *, max_events: int = HISTORY_MAX_EVENTS
) -> list[dict]:
    """Build the canonical ``history`` list from the carrier's event list.

    Each entry is ``{timestamp, status, raw_status}`` — identical across all
    suite carriers, and top-level (not under ``raw``) so it survives the
    aggregator's ``strip_raw()``. ``raw_status`` is the carrier's own text, or
    its event code when the API has no human-readable text. Sorted oldest →
    newest and capped to the most recent ``max_events``.

    Cainiao ships the whole timeline as ``detailList`` in the same response, so
    enabling history costs no extra request. Each entry carries its time (see
    :func:`event_time`), a human-readable ``desc``/``standerdDesc`` — that spelling is
    Cainiao's, not a typo here — and an ``actionCode`` we map where we can.
    """
    parseable: list[tuple[datetime, dict]] = []
    unparseable: list[dict] = []
    for event in events or []:
        if not isinstance(event, dict):
            continue
        timestamp = event_time(event)
        if not timestamp:
            continue
        entry = {
            "timestamp": timestamp,
            "status": map_event_status(event.get("actionCode")),
            "raw_status": (
                event.get("standerdDesc")
                or event.get("desc")
                or event.get("actionCode")
            ),
        }
        parsed = parse_iso(timestamp)
        if parsed is None:
            unparseable.append(entry)
        else:
            parseable.append((parsed, entry))
    parseable.sort(key=lambda item: item[0])
    ordered = [entry for _, entry in parseable] + unparseable
    return ordered[-max_events:]


def tracking_url(tracking_code: str | None) -> str | None:
    """Construct the consumer tracking deep-link for a parcel."""
    if not tracking_code:
        return None
    return TRACKING_URL.format(tracking_code=tracking_code)


def handoff_number(raw: dict) -> str | None:
    """Return the local carrier's own tracking number, if Cainiao knows it.

    A cross-border parcel is handed to a national carrier for the last leg, and
    Cainiao exposes that carrier's number. Kept under ``raw`` rather than
    promoted to a top-level canonical key: the same physical parcel can then
    show up twice in the aggregator — once as Cainiao, once as the local carrier
    — and this number is what a future deduplication would key on. Promoting it
    is a suite-wide contract change, not a Cainiao decision.

    ``copyRealMailNo`` is the clean value when present; ``realMailNo`` is a
    display string with the number embedded in it, alongside the carrier name.
    """
    clean = raw.get("copyRealMailNo")
    if isinstance(clean, str) and clean.strip():
        return clean.strip()

    display = raw.get("realMailNo")
    if isinstance(display, str):
        match = _EMBEDDED_NUMBER_RE.search(display)
        if match:
            return match.group(0)
    return None


def _moment(value: Any, zone: tzinfo) -> tuple[datetime, bool, str] | None:
    """Return ``(aware datetime, date_only, text)`` for a carrier time, or ``None``.

    A naive time or a bare date gets ``zone``; an aware time keeps its offset
    and, when it came in as a string, its own spelling.
    """
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        moment = datetime.combine(value, time.min, tzinfo=zone)
        return moment, True, moment.isoformat()
    elif isinstance(value, str) and value:
        try:
            if len(value) == 10:
                moment = datetime.combine(
                    date.fromisoformat(value), time.min, tzinfo=zone
                )
                return moment, True, moment.isoformat()
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        if parsed.tzinfo:
            return parsed, False, value
    else:
        return None
    moment = parsed if parsed.tzinfo else parsed.replace(tzinfo=zone)
    return moment, False, moment.isoformat()


def _end_of_day(moment: datetime, zone: tzinfo) -> datetime:
    local = moment.astimezone(zone)
    return datetime.combine(local.date(), time(23, 59, 59), tzinfo=zone)


def planned_window(
    start: Any, end: Any, *, zone: tzinfo
) -> tuple[str | None, str | None]:
    """Return ``(planned_from, planned_to)`` in the canonical window shape.

    ``start`` and ``end`` are ISO strings, dates or datetimes, or ``None``; an
    epoch number must be converted first (see ``to_iso_timestamp``). A window
    keeps both ends. One moment with a time ends at ``23:59:59`` the same local
    day; a date covers ``00:00:00`` to ``23:59:59``; two dates run from the
    first day's start to the last day's end. Equal values are one moment,
    reversed values are swapped, and ``planned_to`` is never set without
    ``planned_from``. ``zone`` is the carrier's own zone: it dates naive times
    and bare dates and decides which day a moment ends on, so a ``Z`` moment
    still ends on the carrier's local day. When nothing is left of that day
    after the moment, there is no ``planned_to``.
    """
    first = _moment(start, zone)
    last = _moment(end, zone)
    if first is None:
        first, last = last, None
    if first is None:
        return None, None

    def closing(moment: tuple[datetime, bool, str]) -> datetime:
        return _end_of_day(moment[0], zone) if moment[1] else moment[0]

    if last is not None and closing(last) < first[0]:
        first, last = last, first
    if last is not None and closing(last) == first[0]:
        last = None

    if last is None:
        end_of_day = _end_of_day(first[0], zone)
        return first[2], end_of_day.isoformat() if end_of_day > first[0] else None
    return first[2], closing(last).isoformat() if last[1] else last[2]


_NO_WINDOW_STATUSES = frozenset(
    {ParcelStatus.AT_PICKUP_POINT, ParcelStatus.RETURNING, ParcelStatus.DELIVERED}
)


def planned_for_status(
    status: ParcelStatus, planned_from: str | None, planned_to: str | None
) -> tuple[str | None, str | None]:
    """Empty the delivery window once the parcel is at its destination or done."""
    if status in _NO_WINDOW_STATUSES:
        return None, None
    return planned_from, planned_to


def is_pickup(
    route_flag: bool | None,
    status: ParcelStatus,
    event_statuses: Iterable[ParcelStatus | None] = (),
) -> bool:
    """Whether the delivery route ends at a pickup point.

    The carrier's own route flag wins; otherwise the parcel having reached
    ``AT_PICKUP_POINT`` at any point counts, so the value survives collection.
    """
    if route_flag:
        return True
    return status is ParcelStatus.AT_PICKUP_POINT or any(
        event is ParcelStatus.AT_PICKUP_POINT for event in event_statuses
    )


def normalize_parcel(raw: dict, *, include_history: bool = False) -> dict:
    """Return a carrier-agnostic parcel dict with the payload under ``raw``.

    The **keys of the returned dict are the contract**: every carrier in the
    suite returns exactly these, in this order, and the aggregator and
    cross-carrier dashboards depend on it. A key Cainiao does not expose is
    ``None`` — never omitted.

    What Cainiao does not give us, and why the ``None``s are intentional:

    * **``sender`` / ``receiver``** — the endpoint is anonymous, keyed on the
      number alone, so it names neither party. ``destCpInfo.cpName`` is the
      *handoff carrier*, not the sender, and lives under ``raw``.
    * **``pickup_point``** — Cainiao never names the pickup point.
      ``pickup`` is ``True`` once any timeline event reached a pickup point,
      and stays ``True`` after collection.
    * **``weight`` / ``dimensions``** — never exposed on consumer tracking.

    ``planned_from`` / ``planned_to`` come from ``globalEtaInfo.deliveryMinTime``
    / ``deliveryMaxTime`` (confirmed live 2026-08-24). When the two agree it is
    one moment, which runs to the end of that day in Home Assistant's zone
    (Cainiao spans several countries and names no zone). The window is cleared
    at a pickup point, on a return and once delivered.

    ``delivered_at`` comes from the latest trace's time (see :func:`event_time`),
    which is the delivery scan once the parcel is delivered.

    ``raw`` keeps everything Cainiao sends that has no canonical home:
    ``originCountry`` / ``destCountry``, the handoff carrier in ``destCpInfo``,
    and each event's ``time`` / ``timeStr`` / ``timeZone`` as Cainiao sent them.
    """
    tracking_code = raw.get("mailNo")
    status = map_parcel_status(raw)
    delivered = status is ParcelStatus.DELIVERED

    latest_trace = raw.get("latestTrace") or {}

    eta = raw.get("globalEtaInfo") or {}
    planned_from, planned_to = planned_for_status(
        status,
        *planned_window(
            to_iso_timestamp(eta.get("deliveryMinTime")),
            to_iso_timestamp(eta.get("deliveryMaxTime")),
            zone=dt_util.get_default_time_zone(),
        ),
    )
    event_statuses = [
        _lookup(event.get("actionCode"))
        for event in [*(raw.get("detailList") or []), latest_trace]
        if isinstance(event, dict)
    ]

    return {
        "carrier": "Cainiao",
        "barcode": tracking_code,
        "sender": None,
        "receiver": None,
        "contents": None,
        "status": status,
        "raw_status": raw.get("statusDesc")
        or latest_trace.get("standerdDesc")
        or latest_trace.get("desc")
        or raw.get("status"),
        "delivered": delivered,
        "delivered_at": (event_time(latest_trace) if delivered else None),
        "planned_from": planned_from,
        "planned_to": planned_to,
        "pickup": is_pickup(None, status, event_statuses),
        "pickup_point": None,
        "url": tracking_url(tracking_code),
        "weight": None,
        "dimensions": None,
        "history": build_history(raw.get("detailList")) if include_history else None,
        "raw": raw,
    }


def sort_parcels_by_ts(
    parcels: list[dict], key_field: str, *, descending: bool = False
) -> list[dict]:
    """Return normalised parcels sorted by the ISO timestamp at ``key_field``.

    The suite's sort contract: incoming/outgoing ascending on ``planned_from``,
    delivered descending on ``delivered_at``. Parcels whose value is missing or
    unparseable always sort to the end, regardless of ``descending``.
    """
    with_ts: list[tuple[datetime, dict]] = []
    without_ts: list[dict] = []
    for parcel in parcels:
        parsed = parse_iso(parcel.get(key_field))
        if parsed is None:
            without_ts.append(parcel)
        else:
            with_ts.append((parsed, parcel))
    with_ts.sort(key=lambda item: item[0], reverse=descending)
    return [parcel for _, parcel in with_ts] + without_ts


def apply_delivered_filter(parcels: list[dict], entry: ConfigEntry) -> list[dict]:
    """Trim the delivered list per the entry's retention option.

    ``parcels`` must already be sorted newest-first. ``days`` keeps deliveries
    from the last N days (an unparseable ``delivered_at`` is kept rather than
    silently dropped); the ``parcels`` type keeps the N most recent. Parcels
    stay *tracked* either way — this only controls what the delivered sensor
    shows.
    """
    options = entry.options
    filter_type = options.get(CONF_DELIVERED_FILTER_TYPE, DEFAULT_DELIVERED_FILTER_TYPE)
    amount = int(
        options.get(CONF_DELIVERED_FILTER_AMOUNT, DEFAULT_DELIVERED_FILTER_AMOUNT)
    )
    if filter_type == "days":
        cutoff = datetime.now(UTC) - timedelta(days=amount)
        return [
            parcel
            for parcel in parcels
            if (parsed := parse_iso(parcel.get("delivered_at"))) is None
            or parsed >= cutoff
        ]
    return parcels[:amount]
