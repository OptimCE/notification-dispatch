"""Keep ``email_suppression`` current from the provider's own blocklist.

Brevo reports hard bounces, complaints and unsubscribes **asynchronously, by
webhook only** — a send returns ``201`` and the bounce arrives minutes later.
This service has no inbound HTTP surface by design (it is a worker; nothing
about sending mail requires listening), so a webhook is not available to it.

Without a replacement, ``email_suppression`` would only ever be written from the
handful of failures we observe at send time, and §1.6's "a hard bounce must stop
future sends to that address" would be false for the production transport. So
the sync runs the other way round: the worker periodically PULLs Brevo's own
blocked-contact list, which is the same data the webhook would have pushed, just
later. Outbound only — no port, no gateway route, no inbound authentication to
get wrong.

``startDate`` + ``endDate`` make each pass incremental after the first. Brevo
refuses one without the other, and refuses a date in the future.
"""

from __future__ import annotations

import datetime
import logging
from dataclasses import dataclass
from typing import Any

import httpx

from core.config import Settings
from domain.message import SuppressionReason
from infra.outbound_repository import OutboundRepository

logger = logging.getLogger(__name__)

_PAGE_SIZE = 100
# Bounded so a provider returning an unbounded list cannot spin forever.
_MAX_PAGES = 50
# How far each incremental pass reaches back before the previous one, so a
# contact blocked around the boundary is never skipped. `suppress` is idempotent:
# re-seeing one costs nothing.
_OVERLAP = datetime.timedelta(days=1)

# Brevo's blocked-contact reasons -> our coded values. Anything unrecognised is
# recorded as a hard bounce: over-suppressing an address is recoverable by hand,
# under-suppressing one burns the sending domain's reputation.
_REASON_MAP = {
    "hardBounce": SuppressionReason.HARD_BOUNCE,
    "hard_bounce": SuppressionReason.HARD_BOUNCE,
    "spam": SuppressionReason.COMPLAINT,
    "complaint": SuppressionReason.COMPLAINT,
    "unsubscribed": SuppressionReason.UNSUBSCRIBED,
    "unsubscribedViaMA": SuppressionReason.UNSUBSCRIBED,
    "unsubscribedViaEmail": SuppressionReason.UNSUBSCRIBED,
    "unsubscribedViaApi": SuppressionReason.UNSUBSCRIBED,
    "adminBlocked": SuppressionReason.MANUAL,
    "contactFlaggedAsSpam": SuppressionReason.COMPLAINT,
}


@dataclass(frozen=True, slots=True)
class SyncResult:
    """What one pass did.

    ``complete`` is False when the provider could not be reached or refused a
    page, so contacts may be missing. ``seen`` alone cannot say that: a refused
    pass and a quiet day both see 0.
    """

    seen: int
    complete: bool


def next_since(result: SyncResult, *, now: datetime.datetime) -> datetime.datetime | None:
    """Where the pass after ``result`` starts. None reads the whole list.

    After an incomplete pass the next one starts over, without dates. Nothing it
    missed is skipped, however long the outage, and a window the provider refuses
    cannot be sent again for ever.
    """
    return now - _OVERLAP if result.complete else None


async def sync_provider_suppressions(
    *,
    repo: OutboundRepository,
    cfg: Settings,
    since: datetime.datetime | None,
    client: httpx.AsyncClient | None = None,
) -> SyncResult:
    """Pull the contacts blocked since ``since`` (all of them if None), record them.

    A no-op for any transport other than Brevo — SMTP has no equivalent list, and
    its hard bounces are already classified at send time.
    """
    if cfg.EMAIL_TRANSPORT.strip().upper() != "BREVO" or not cfg.BREVO_API_KEY.strip():
        return SyncResult(seen=0, complete=True)

    owns_client = client is None
    http = client or httpx.AsyncClient(
        timeout=httpx.Timeout(cfg.BREVO_TIMEOUT_SECONDS),
        headers={"api-key": cfg.BREVO_API_KEY, "accept": "application/json"},
    )
    window: dict[str, str] = {}
    if since is not None:
        # Both or neither (400 `missing_parameter` otherwise). Today in UTC is never
        # a future date for Brevo; what it blocks later today, the overlap of the
        # next pass picks up.
        window = {
            "startDate": since.date().isoformat(),
            "endDate": datetime.datetime.now(datetime.UTC).date().isoformat(),
        }
    seen = 0
    try:
        for page in range(_MAX_PAGES):
            params: dict[str, Any] = {"limit": _PAGE_SIZE, "offset": page * _PAGE_SIZE, **window}
            try:
                response = await http.get(
                    f"{cfg.BREVO_BASE_URL.rstrip('/')}/v3/smtp/blockedContacts", params=params
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                # Best-effort by design: the send path still classifies what it
                # can see, and the next tick tries again. A provider outage must
                # not take the dispatch loop down with it.
                logger.warning("Brevo suppression sync unreachable: %s", exc)
                return SyncResult(seen=seen, complete=False)
            if response.status_code != 200:
                logger.warning(
                    "Brevo suppression sync returned %s: %s",
                    response.status_code,
                    response.text[:200],
                )
                return SyncResult(seen=seen, complete=False)

            contacts = _contacts(response)
            if not contacts:
                return SyncResult(seen=seen, complete=True)
            for contact in contacts:
                address = str(contact.get("email", "")).strip()
                if not address:
                    continue
                reason = _REASON_MAP.get(
                    str(contact.get("reason", {}).get("code", ""))
                    if isinstance(contact.get("reason"), dict)
                    else str(contact.get("reason", "")),
                    SuppressionReason.HARD_BOUNCE,
                )
                await repo.suppress(
                    address, reason=reason, detail=f"brevo blockedContacts: {contact.get('reason')}"
                )
                seen += 1
            if len(contacts) < _PAGE_SIZE:
                return SyncResult(seen=seen, complete=True)
        # Complete all the same: the list comes newest first, and reading it again
        # would stop at the same page.
        logger.warning("Brevo suppression sync hit the %s-page cap", _MAX_PAGES)
        return SyncResult(seen=seen, complete=True)
    finally:
        if owns_client:
            await http.aclose()


def _contacts(response: httpx.Response) -> list[dict[str, Any]]:
    try:
        body = response.json()
    except ValueError:
        return []
    if isinstance(body, dict):
        contacts = body.get("contacts", [])
        return [c for c in contacts if isinstance(c, dict)] if isinstance(contacts, list) else []
    return []
