"""The pull of Brevo's blocked-contact list into ``email_suppression``.

`FakeBrevo` enforces the date rules of the real endpoint instead of accepting
whatever it is sent. A fake that answered 200 to a lone `startDate` is how every
pass after the first could be refused in production with nothing red here.
"""

import datetime

import httpx
import pytest
from sqlalchemy import text

from core.config import Settings
from domain.message import SuppressionReason
from infra.outbound_repository import OutboundRepository
from worker.suppression import SyncResult, next_since, sync_provider_suppressions

NOW = datetime.datetime.now(datetime.UTC)
YESTERDAY = NOW - datetime.timedelta(days=1)


def _settings(**overrides) -> Settings:
    base = {
        "ENV": "test",
        "CRM_DATABASE_URL": "postgresql+asyncpg://x/y",
        "EMAIL_TRANSPORT": "BREVO",
        "EMAIL_FROM_ADDRESS": "no-reply@optimce.test",
        "BREVO_API_KEY": "key",
        "BREVO_BASE_URL": "https://api.brevo.test",
    }
    return Settings(**{**base, **overrides})


def _contact(email: str, code: str = "hardBounce") -> dict:
    return {
        "email": email,
        "senderEmail": "no-reply@optimce.test",
        "reason": {"code": code, "message": "whatever"},
        "blockedAt": "2026-12-15T12:30:00Z",
    }


def _refusal(code: str, message: str) -> httpx.Response:
    return httpx.Response(400, json={"code": code, "message": message})


class FakeBrevo:
    """`GET /v3/smtp/blockedContacts`, with the documented rules on its dates."""

    def __init__(self, contacts: list[dict] | None = None, *, fail_from_page: int | None = None):
        self.contacts = contacts or []
        self.requests: list[httpx.QueryParams] = []
        # Answer 503 from this page on; None never does.
        self.fail_from_page = fail_from_page

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v3/smtp/blockedContacts"
        params = request.url.params
        self.requests.append(params)

        start, end = params.get("startDate"), params.get("endDate")
        if start and not end:
            return _refusal("missing_parameter", "End date is mandatory with start date")
        if end and not start:
            return _refusal("missing_parameter", "Start date is mandatory with end date")
        today = datetime.datetime.now(datetime.UTC).date()
        for value in (start, end):
            if value and datetime.date.fromisoformat(value) > today:
                return _refusal("invalid_parameter", "Date cannot be in the future")

        limit, offset = int(params["limit"]), int(params["offset"])
        if self.fail_from_page is not None and offset // limit >= self.fail_from_page:
            return httpx.Response(503, text="unavailable")
        return httpx.Response(
            200,
            json={"contacts": self.contacts[offset : offset + limit], "count": len(self.contacts)},
        )


async def _sync(session, handler, *, since=None, **overrides) -> SyncResult:
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        return await sync_provider_suppressions(
            repo=OutboundRepository(session), cfg=_settings(**overrides), since=since, client=client
        )


async def _suppressed(session) -> dict[str, int]:
    result = await session.execute(text("SELECT email, reason FROM email_suppression"))
    return {row[0]: row[1] for row in result.all()}


# ---- the request -----------------------------------------------------------


async def test_the_first_pass_pulls_the_whole_list_without_dates(db_session):
    brevo = FakeBrevo([_contact("Gone@Example.test")])

    result = await _sync(db_session, brevo)

    assert result == SyncResult(seen=1, complete=True)
    assert "startDate" not in brevo.requests[0]
    assert "endDate" not in brevo.requests[0]
    assert await _suppressed(db_session) == {"gone@example.test": SuppressionReason.HARD_BOUNCE}


async def test_an_incremental_pass_sends_both_dates(db_session):
    """Brevo answers 400 to a `startDate` without its `endDate`."""
    brevo = FakeBrevo([_contact("gone@example.test")])

    result = await _sync(db_session, brevo, since=YESTERDAY)

    assert result == SyncResult(seen=1, complete=True)
    assert brevo.requests[0]["startDate"] == YESTERDAY.date().isoformat()
    assert "endDate" in brevo.requests[0]
    assert await _suppressed(db_session) == {"gone@example.test": SuppressionReason.HARD_BOUNCE}


async def test_every_page_is_read_with_the_same_window(db_session):
    brevo = FakeBrevo([_contact(f"gone-{i}@example.test") for i in range(150)])

    result = await _sync(db_session, brevo, since=YESTERDAY)

    assert result == SyncResult(seen=150, complete=True)
    assert [request["offset"] for request in brevo.requests] == ["0", "100"]
    assert len({(r["startDate"], r["endDate"]) for r in brevo.requests}) == 1
    assert len(await _suppressed(db_session)) == 150


@pytest.mark.parametrize("overrides", [{"EMAIL_TRANSPORT": "SMTP"}, {"BREVO_API_KEY": ""}])
async def test_nothing_is_called_unless_brevo_is_the_transport(db_session, overrides):
    brevo = FakeBrevo([_contact("gone@example.test")])

    assert await _sync(db_session, brevo, **overrides) == SyncResult(seen=0, complete=True)
    assert brevo.requests == []


# ---- the reason ------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        # The complete enum of the API reference.
        ("hardBounce", SuppressionReason.HARD_BOUNCE),
        ("contactFlaggedAsSpam", SuppressionReason.COMPLAINT),
        ("unsubscribedViaMA", SuppressionReason.UNSUBSCRIBED),
        ("unsubscribedViaEmail", SuppressionReason.UNSUBSCRIBED),
        ("unsubscribedViaApi", SuppressionReason.UNSUBSCRIBED),
        ("adminBlocked", SuppressionReason.MANUAL),
        # Unknown: blocked all the same, see `_REASON_MAP`.
        ("somethingNew", SuppressionReason.HARD_BOUNCE),
    ],
)
async def test_each_documented_reason_code_is_mapped(db_session, code, reason):
    await _sync(db_session, FakeBrevo([_contact("member@example.test", code)]))

    assert await _suppressed(db_session) == {"member@example.test": reason}


# ---- failures and the cursor -----------------------------------------------


async def test_a_refused_pass_is_incomplete_and_the_next_one_reads_everything(db_session):
    """A cursor that moved past a failure would skip whatever it did not read."""
    failed = await _sync(
        db_session, lambda request: _refusal("invalid_parameter", "no"), since=YESTERDAY
    )
    assert failed == SyncResult(seen=0, complete=False)

    brevo = FakeBrevo([_contact("gone@example.test")])
    recovered = await _sync(db_session, brevo, since=next_since(failed, now=NOW))

    assert recovered == SyncResult(seen=1, complete=True)
    assert "startDate" not in brevo.requests[0]


async def test_an_unreachable_provider_is_an_incomplete_pass(db_session):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    assert await _sync(db_session, handler) == SyncResult(seen=0, complete=False)


async def test_a_failure_midway_keeps_the_pages_already_read(db_session):
    brevo = FakeBrevo([_contact(f"gone-{i}@example.test") for i in range(150)], fail_from_page=1)

    assert await _sync(db_session, brevo) == SyncResult(seen=100, complete=False)
    assert len(await _suppressed(db_session)) == 100


def test_the_cursor_overlaps_a_complete_pass_by_a_day():
    assert next_since(SyncResult(seen=0, complete=True), now=NOW) == YESTERDAY
    assert next_since(SyncResult(seen=3, complete=False), now=NOW) is None
