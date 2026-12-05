"""A capture's larger granted figure raises the award's size (#913, decision 199).

Brokers add dividend units to an award each quarter, so the granted figure an
award capture reports grows (here 100 granted, 104 after a dividend). A
larger figure is the change ``grant_increase``, applied with the capture's
other changes; a smaller one stays the conflict ``grant_changed``, corrected
with ``PATCH /awards/{id}``. Unvested units are computed (granted - cancelled
- vested), so the extra units need no tranche of their own.

Everything is synthetic.
"""

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from purser.core import awards as core_awards
from purser.holdings import awards
from purser.ledger import LedgerError
from purser.models import Account, AuditLog, Award
from tests.conftest import now, today
from tests.test_lots_service import _as_of, _broker, _symbol

GRANTED_ON = date(2024, 1, 15)


# --------------------------------------------------------------------------
# The planner (pure)
# --------------------------------------------------------------------------


def _known(granted: str, *, reported_vested: str | None = "25") -> core_awards.KnownAward:
    return core_awards.KnownAward(
        id=uuid.UUID(int=1),
        grant_ref="g-1",
        symbol="EXMP",
        granted_on=GRANTED_ON,
        granted=Decimal(granted),
        cancelled=Decimal(0),
        reported_vested=Decimal(reported_vested) if reported_vested is not None else None,
        reported_as_of=date(2026, 1, 1) if reported_vested is not None else None,
        vests=(
            core_awards.KnownVest(
                uuid.UUID(int=2), date(2027, 1, 15), 1, Decimal("25"), "scheduled"
            ),
        ),
    )


def _captured(
    granted: str, *, next_vest: str = "25", vested: str | None = "30"
) -> core_awards.AwardIn:
    return core_awards.AwardIn(
        index=0,
        grant_ref="g-1",
        symbol="EXMP",
        granted_on=GRANTED_ON,
        granted=Decimal(granted),
        cancelled=None,
        reported_vested=Decimal(vested) if vested is not None else None,
        schedule=(core_awards.VestIn(date(2027, 1, 15), Decimal(next_vest), 1),),
    )


def _plan(a: core_awards.AwardIn, k: core_awards.KnownAward, *, stale: bool = False):
    return core_awards.plan_awards([a], [k], as_of=date(2026, 6, 1), complete=True, stale=stale)


class TestPlanner:
    def test_a_larger_figure_is_a_change_applied_first(self) -> None:
        plan = _plan(_captured("104", next_vest="29"), _known("100"))
        assert plan.conflicts == ()
        first, *rest = plan.changes
        assert (first.kind, first.quantity, first.before) == (
            "grant_increase",
            Decimal("104"),
            Decimal("100"),
        )
        # The award's other changes are kept.
        assert {c.kind for c in rest} == {"reported_vested", "reschedule"}

    def test_a_smaller_figure_stays_a_conflict(self) -> None:
        plan = _plan(_captured("96", next_vest="21"), _known("100"))
        assert plan.changes == ()
        assert [c.code for c in plan.conflicts] == ["grant_changed"]

    def test_the_same_figure_raises_nothing(self) -> None:
        plan = _plan(_captured("100"), _known("100"))
        assert "grant_increase" not in {c.kind for c in plan.changes}

    def test_a_stale_capture_raises_nothing(self) -> None:
        plan = _plan(_captured("104"), _known("100"), stale=True)
        assert plan.changes == ()
        assert {c.code for c in plan.conflicts} == {"stale_capture"}


# --------------------------------------------------------------------------
# Through preview and commit
# --------------------------------------------------------------------------


def _capture(
    account: Account,
    symbol: str,
    granted: str,
    *,
    next_vest: str = "25",
    days: int = 0,
) -> awards.AwardCaptureIn:
    return awards.AwardCaptureIn(
        account=str(account.id),
        as_of=_as_of() + timedelta(days=days),
        captured_at=now() + timedelta(seconds=days),
        completeness="complete",
        awards=(
            awards.AwardIn(
                grant_ref="G-1",
                symbol=symbol,
                granted_on=GRANTED_ON,
                granted_quantity=Decimal(granted),
                vested_quantity=Decimal("25"),
                schedule=(
                    awards.VestIn(today() + timedelta(days=90), Decimal(next_vest)),
                    awards.VestIn(today() + timedelta(days=455), Decimal("25")),
                ),
            ),
        ),
    )


def _commit(session: Session, capture: awards.AwardCaptureIn) -> awards.AwardPreview:
    preview = awards.preview_awards(session, capture)
    awards.commit_awards(session, capture, expect_hash=preview.plan_hash, token=None)
    return preview


def _award(session: Session, account: Account) -> Award:
    return session.execute(select(Award).where(Award.account_id == account.id)).scalar_one()


def _unvested(session: Session, account: Account) -> Decimal:
    [u] = awards.unvested(session, account)
    return Decimal(u.units)


class TestCommit:
    def test_a_quarters_dividend_units_raise_the_award_and_its_next_vest(
        self, db_session: Session
    ) -> None:
        account, symbol = _broker(db_session), _symbol()
        _commit(db_session, _capture(account, symbol, "100"))
        assert _unvested(db_session, account) == Decimal("75")

        raised = _capture(account, symbol, "104", next_vest="29", days=1)
        preview = _commit(db_session, raised)  # no skip_conflicts needed
        assert preview.conflicts == 0
        assert [c.kind for c in preview.plan.changes] == ["grant_increase", "reschedule"]
        award = _award(db_session, account)
        assert Decimal(award.granted_quantity) == Decimal("104")
        assert _unvested(db_session, account) == Decimal("79")

        row = db_session.execute(
            select(AuditLog)
            .where(AuditLog.action == "capture.apply")
            .order_by(AuditLog.seq.desc())
            .limit(1)
        ).scalar_one()
        (increase,) = [
            c for c in row.before_after["after"]["changes"] if c["kind"] == "grant_increase"
        ]
        assert (Decimal(increase["before"]), Decimal(increase["quantity"])) == (
            Decimal("100"),
            Decimal("104"),
        )
        assert increase["award_id"] == str(award.id)

    def test_with_the_schedule_unchanged_the_extra_units_have_no_date_yet(
        self, db_session: Session
    ) -> None:
        account, symbol = _broker(db_session), _symbol()
        _commit(db_session, _capture(account, symbol, "100"))
        _commit(db_session, _capture(account, symbol, "104", days=1))
        [view] = awards.award_views(db_session, account)
        assert Decimal(view.award.granted_quantity) == Decimal("104")
        assert view.unvested == Decimal("79")
        assert view.scheduled == Decimal("50")

    def test_a_smaller_figure_is_still_refused(self, db_session: Session) -> None:
        account, symbol = _broker(db_session), _symbol()
        _commit(db_session, _capture(account, symbol, "100"))
        smaller = _capture(account, symbol, "96", next_vest="21", days=1)
        preview = awards.preview_awards(db_session, smaller)
        assert {c.code for c in preview.plan.conflicts} == {"grant_changed"}
        assert Decimal(_award(db_session, account).granted_quantity) == Decimal("100")

    def test_a_vest_carrying_the_dividend_units_fits_the_raised_grant(
        self, db_session: Session
    ) -> None:
        """A grant whose schedule fills it: a vest of 29 units (25 scheduled
        plus 4 dividend units) is refused against 100 granted and recorded
        once a capture has raised the grant to 104."""
        account, symbol = _broker(db_session), _symbol()

        def capture(granted: str, days: int) -> awards.AwardCaptureIn:
            return awards.AwardCaptureIn(
                account=str(account.id),
                as_of=_as_of() + timedelta(days=days),
                captured_at=now() + timedelta(seconds=days),
                completeness="complete",
                awards=(
                    awards.AwardIn(
                        grant_ref="G-1",
                        symbol=symbol,
                        granted_on=GRANTED_ON,
                        granted_quantity=Decimal(granted),
                        vested_quantity=Decimal("25"),
                        schedule=tuple(
                            awards.VestIn(today() + timedelta(days=d), Decimal("25"))
                            for d in (90, 180, 270)
                        ),
                    ),
                ),
            )

        _commit(db_session, capture("100", 0))
        award = _award(db_session, account)

        def vest(**kw: object) -> object:
            return awards.record_vest(
                db_session,
                award=str(award.id),
                vest_date=today() + timedelta(days=90),
                gross_quantity=Decimal("29"),
                fmv=Decimal("40.00"),
                token=None,
                dry_run=True,
                today=today() + timedelta(days=90),
                **kw,
            )

        with pytest.raises(LedgerError, match="exceed"):
            vest()
        _commit(db_session, capture("104", 1))
        vest()  # fits now


class TestBaselineDate:
    """The check and the stored award agree on the reported baseline's date
    (#1120 review): a capture that reports the same vested count as before
    leaves its date unchanged when committed, so the check reads it at that
    date too. Before, the check dated it at the capture's as_of, a vest
    recorded between the two dates counted inside the baseline for the check
    and after it once stored, and the award ended over its grant."""

    def test_a_capture_with_an_unchanged_count_cannot_leave_the_award_over(
        self, db_session: Session
    ) -> None:
        account, symbol = _broker(db_session), _symbol()

        def capture(as_of: date, schedule: tuple[int, ...]) -> awards.AwardCaptureIn:
            return awards.AwardCaptureIn(
                account=str(account.id),
                as_of=as_of,
                captured_at=now() - timedelta(days=(today() - as_of).days),
                completeness="complete",
                awards=(
                    awards.AwardIn(
                        grant_ref="G-1",
                        symbol=symbol,
                        granted_on=GRANTED_ON,
                        granted_quantity=Decimal("1000"),
                        vested_quantity=Decimal("250"),
                        schedule=tuple(
                            awards.VestIn(today() + timedelta(days=d), Decimal("250"))
                            for d in schedule
                        ),
                    ),
                ),
            )

        _commit(db_session, capture(today() - timedelta(days=30), (-15, 90, 180)))
        award = _award(db_session, account)
        awards.record_vest(
            db_session,
            award=str(award.id),
            vest_date=today() - timedelta(days=15),
            gross_quantity=Decimal("250"),
            withheld_quantity=Decimal("250"),
            fmv=Decimal("40.00"),
            token=None,
        )
        # Still "250 vested" (the broker has not counted the recorded vest),
        # and a new vest added: 500 vested + 750 scheduled > 1,000 granted.
        later = capture(today() - timedelta(days=10), (90, 180, 270))
        preview = awards.preview_awards(db_session, later)
        (conflict,) = preview.plan.conflicts
        assert conflict.code == "schedule_exceeds_grant"
        assert preview.plan.changes == ()
        # It says what does not fit, in units, and the ways out.
        as_of = (today() - timedelta(days=30)).isoformat()
        assert conflict.message.startswith(
            f"award 0: vested 500 (the broker's 250 as of {as_of} plus 250 Purser recorded "
            "after it), scheduled 750 and cancelled 0 come to 1250, more than the 1000 granted."
        )
        assert "updated vested count" in conflict.message
        assert "reverse a recorded vest" in conflict.message
        [view] = awards.award_views(db_session, account)
        assert view.vested + view.scheduled <= Decimal(view.award.granted_quantity)


def test_the_preview_shows_the_size_a_raise_replaces(admin_client: TestClient) -> None:
    """A preview's grant_increase carries the size it replaces (``before``),
    over REST and MCP alike, so a typo (100 to 100000) shows as a change from
    100, not only as a new figure (#1120 review)."""
    from tests.test_lots_api import _headers

    resp = admin_client.post(
        "/accounts", json={"name": "Plan", "type": "brokerage", "path": "assets.plan"}
    )
    assert resp.status_code == 201, resp.text
    broker = resp.json()["id"]
    assert (
        admin_client.patch(f"/accounts/{broker}", json={"holdings_source": "manual"}).status_code
        == 200
    )
    writer = _headers(admin_client, ["read", "write"])

    def body(granted: str, days: int) -> dict[str, object]:
        return {
            "as_of": (_as_of() + timedelta(days=days)).isoformat(),
            "captured_at": (now() + timedelta(seconds=days)).isoformat(),
            "completeness": "complete",
            "awards": [
                {
                    "grant_ref": "GRANT-1",
                    "symbol": "EXMP",
                    "granted_on": GRANTED_ON.isoformat(),
                    "granted_quantity": granted,
                    "vested_quantity": "25",
                    "schedule": [
                        {"vest_date": (today() + timedelta(days=90)).isoformat(), "quantity": "25"}
                    ],
                }
            ],
        }

    first = admin_client.post(
        f"/accounts/{broker}/award-captures", json=body("100", 0), headers=writer
    )
    assert first.status_code == 200, first.text
    done = admin_client.post(
        f"/accounts/{broker}/award-captures",
        json={**body("100", 0), "dry_run": False, "expect_hash": first.json()["plan_hash"]},
        headers=writer,
    )
    assert done.status_code == 200 and done.json()["applied"], done.text
    preview = admin_client.post(
        f"/accounts/{broker}/award-captures", json=body("100000", 1), headers=writer
    )
    assert preview.status_code == 200, preview.text
    (increase,) = [c for c in preview.json()["changes"] if c["kind"] == "grant_increase"]
    assert Decimal(increase["before"]) == Decimal("100")
    assert Decimal(increase["quantity"]) == Decimal("100000")


# --------------------------------------------------------------------------
# A sequence of captures and vests through the real write paths
# --------------------------------------------------------------------------

_STEPS = st.lists(
    st.one_of(
        st.tuples(
            st.just("capture"),
            st.sampled_from([0, 0, 4, 12]),  # granted units added
            st.sampled_from([0, 0, 4]),  # cancelled units added
            st.sampled_from(["same", "none", "bump"]),  # the reported vested count
            st.sampled_from(["same", "reestimate", "add"]),  # the schedule
        ),
        st.tuples(st.just("vest"), st.sampled_from([0, 4]), st.just(0), st.just(""), st.just("")),
    ),
    min_size=1,
    max_size=8,
)


@settings(
    max_examples=100, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(steps=_STEPS)
# The #1120 review's case, always run: five plain captures move as_of past
# the first scheduled vest (today-25), that vest is recorded, then a capture
# repeats the broker's count and adds a vest. Against the old check it stores
# the award over its grant.
@example(
    steps=[("capture", 0, 0, "same", "same")] * 5
    + [("vest", 0, 0, "", ""), ("capture", 0, 0, "same", "add")]
)
def test_captures_and_vests_in_any_order_keep_the_award_within_its_grant(
    db_session: Session, steps: list[tuple[str, int, int, str, str]]
) -> None:
    """Captures (raises, cancellations, re-estimates, new vests, reported
    vested counts) and recorded vests in random order, through
    ``preview_awards``/``commit_awards`` and ``record_vest`` on Postgres.
    After every step: vested + scheduled + cancelled never exceeds the
    granted units (``check_entitlement`` refuses otherwise), cancelled never
    exceeds granted, a capture never lowers the granted units, and a capture
    creates no lot, position event, transaction or posting."""
    from purser.models import AwardVest, Lot, PositionEvent, Posting, Transaction

    savepoint = db_session.begin_nested()
    try:
        account, symbol = _broker(db_session), _symbol()
        start = today() - timedelta(days=30)
        _commit(
            db_session,
            awards.AwardCaptureIn(
                account=str(account.id),
                as_of=start,
                captured_at=now() - timedelta(days=30),
                completeness="complete",
                awards=(
                    awards.AwardIn(
                        grant_ref="G-1",
                        symbol=symbol,
                        granted_on=GRANTED_ON,
                        granted_quantity=Decimal("1000"),
                        vested_quantity=Decimal("100"),
                        schedule=tuple(
                            awards.VestIn(today() + timedelta(days=d), Decimal("200"))
                            for d in (-25, -15, 30, 120)
                        ),
                    ),
                ),
            ),
        )
        award = _award(db_session, account)

        def counts() -> tuple[int, ...]:
            return tuple(
                int(db_session.scalar(select(func.count()).select_from(model)) or 0)
                for model in (Lot, PositionEvent, Transaction, Posting)
            )

        def scheduled() -> list[AwardVest]:
            return list(
                db_session.execute(
                    select(AwardVest)
                    .where(AwardVest.award_id == award.id, AwardVest.status == "scheduled")
                    .order_by(AwardVest.vest_date, AwardVest.ordinal)
                ).scalars()
            )

        day = 0
        for kind, more, cancel, reported, schedule in steps:
            db_session.refresh(award)
            granted = Decimal(award.granted_quantity)
            before = counts()
            with db_session.begin_nested() as step:
                try:
                    if kind == "vest":
                        due = [v for v in scheduled() if v.vest_date <= today()]
                        if not due:
                            step.rollback()
                            continue
                        gross = Decimal(due[0].quantity) + more
                        awards.record_vest(
                            db_session,
                            award=str(award.id),
                            vest_date=due[0].vest_date,
                            ordinal=due[0].ordinal,
                            gross_quantity=gross,
                            withheld_quantity=gross,
                            fmv=Decimal("40.00"),
                            token=None,
                        )
                    else:
                        # Three days a capture, so a vest recorded at today-25 or
                        # today-15 falls between the broker's count and a later
                        # capture within a few steps (the #1120 review's case).
                        day += 3
                        as_of = start + timedelta(days=day)
                        future = [
                            (v.vest_date, Decimal(v.quantity))
                            for v in scheduled()
                            if v.vest_date > as_of
                        ]
                        if schedule == "reestimate" and future:
                            future[0] = (future[0][0], future[0][1] + 4)
                        elif schedule == "add":
                            last = future[-1][0] if future else today()
                            future.append((last + timedelta(days=90), Decimal("200")))
                        count = award.reported_vested_quantity
                        vested = {
                            "same": Decimal(count) if count is not None else None,
                            "none": None,
                            "bump": (Decimal(count) if count is not None else Decimal(0)) + 200,
                        }[reported]
                        capture = awards.AwardCaptureIn(
                            account=str(account.id),
                            as_of=as_of,
                            captured_at=now() - timedelta(days=30 - day),
                            completeness="complete",
                            awards=(
                                awards.AwardIn(
                                    grant_ref="G-1",
                                    symbol=symbol,
                                    granted_on=GRANTED_ON,
                                    granted_quantity=granted + more,
                                    cancelled_quantity=Decimal(award.cancelled_quantity) + cancel,
                                    vested_quantity=vested,
                                    schedule=tuple(awards.VestIn(d, q) for d, q in future),
                                ),
                            ),
                        )
                        preview = awards.preview_awards(db_session, capture)
                        awards.commit_awards(
                            db_session,
                            capture,
                            expect_hash=preview.plan_hash,
                            skip_conflicts=True,
                            token=None,
                        )
                except LedgerError:
                    step.rollback()  # a refused write changes nothing
                    continue
            db_session.refresh(award)
            awards.check_entitlement(db_session, award)  # raises when over the grant
            assert Decimal(award.cancelled_quantity) <= Decimal(award.granted_quantity)
            if kind == "capture":
                assert Decimal(award.granted_quantity) >= granted
                assert counts() == before
    finally:
        savepoint.rollback()
