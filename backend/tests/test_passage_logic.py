"""Decision-flow tests for market passage control using an in-memory storage fake.

No PostgreSQL server is available in this environment, so the storage module
(domain.passage_book) is replaced by an in-memory implementation that mirrors its
function signatures and the active-permit invariants. The decision logic under
test (domain.passage_control) runs unchanged, against the real drip curve math.
"""
from datetime import datetime, timedelta, timezone

import pytest

from domain import passage_control
from domain.contracts import ForecastRevision, ForecastSlot

UTC = timezone.utc


class FakeResult:
    def __init__(self, row=None, rows=None):
        self._row = row
        self._rows = rows if rows is not None else ([row] if row is not None else [])

    def fetchone(self):
        return self._row

    def fetchall(self):
        return self._rows


class FakeConn:
    """Only the signed-trial probe is issued directly by passage_control."""

    def execute(self, sql, params=None):
        if "status='signed'" in sql:
            return FakeResult({"?column?": 1})
        raise AssertionError(f"unexpected direct SQL: {sql}")


class FakePassageBook:
    CHANNEL_LOCK = passage_control.passage_book.CHANNEL_LOCK
    FORECAST_LOCK = passage_control.passage_book.FORECAST_LOCK

    def __init__(self):
        self.channels = {}
        self.revisions = {}
        self._slots = {}
        self.permits = {}
        self.gate_events = {}
        self._channel_seq = self._rev_seq = self._slot_seq = self._permit_seq = self._event_seq = 0

    def reset(self, channel):
        self._channel_seq += 1
        channel = dict(channel, id=self._channel_seq)
        self.channels[channel["id"]] = channel
        return channel

    # -- channels ---------------------------------------------------------
    def lock_channel(self, conn, channel_id, namespace=None):
        pass

    def channel(self, conn, channel_id, *, lock=False):
        return self.channels[channel_id]

    def last_revision(self, conn, channel_id, *, lock=False):
        rows = [r for r in self.revisions.values() if r["channel_id"] == channel_id]
        return max(rows, key=lambda r: r["revision"]) if rows else None

    def insert_revision(self, conn, channel_id, revision, issued_at, recalc_status):
        self._rev_seq += 1
        row = {"id": self._rev_seq, "channel_id": channel_id, "revision": revision,
               "issued_at": issued_at, "recalc_status": recalc_status}
        self.revisions[self._rev_seq] = row
        self._slots[self._rev_seq] = []
        return row

    def mark_revision_committed(self, conn, revision_id):
        self.revisions[revision_id]["recalc_status"] = "committed"
        return self.revisions[revision_id]

    def revision(self, conn, revision_id):
        return self.revisions[revision_id]

    # -- slots ------------------------------------------------------------
    def insert_slot(self, conn, revision_id, index, slot, worst_rain, worst_wind,
                    predicted, upper, out_of_range):
        self._slot_seq += 1
        row = {"id": self._slot_seq, "revision_id": revision_id, "slot_index": index,
               "starts_at": slot.starts_at, "ends_at": slot.ends_at,
               "rain_low_mm_h": slot.rain_low_mm_h, "rain_high_mm_h": slot.rain_high_mm_h,
               "wind_low_m_s": slot.wind_low_m_s, "wind_high_m_s": slot.wind_high_m_s,
               "worst_rain_mm_h": worst_rain, "worst_wind_m_s": worst_wind,
               "predicted_from_wall_mm": predicted, "estimated_upper_mm": upper,
               "out_of_range": out_of_range}
        self._slots[revision_id].append(row)
        return row

    def slots(self, conn, revision_id):
        return list(self._slots[revision_id])

    def clear_slots(self, conn, revision_id):
        self._slots[revision_id] = []

    # -- permits ----------------------------------------------------------
    def insert_permit(self, conn, channel_id, revision_row, decision, valid_from, valid_to,
                      worst_upper, limit, reason):
        self._permit_seq += 1
        row = {"id": self._permit_seq, "channel_id": channel_id,
               "forecast_revision_id": revision_row["id"], "revision": revision_row["revision"],
               "decision": decision, "valid_from": valid_from, "valid_to": valid_to,
               "worst_upper_mm": worst_upper, "limit_mm": limit, "reason": reason,
               "superseded_by": None}
        self.permits[self._permit_seq] = row
        return row

    def active_permit(self, conn, channel_id):
        rows = [p for p in self.permits.values()
                if p["channel_id"] == channel_id and p["superseded_by"] is None]
        assert len(rows) <= 1, "the partial unique index allows only one active permit"
        return rows[0] if rows else None

    def supersede_active_permit(self, conn, channel_id, new_permit_id):
        revoked = [p for p in self.permits.values()
                   if p["channel_id"] == channel_id
                   and p["superseded_by"] is None and p["id"] != new_permit_id]
        for permit in revoked:
            permit["superseded_by"] = new_permit_id
        return revoked

    def set_gate(self, conn, channel_id, gate_status):
        self.channels[channel_id]["gate_status"] = gate_status
        return self.channels[channel_id]

    # -- gate events ------------------------------------------------------
    def get_gate_event(self, conn, idempotency_key):
        return next((e for e in self.gate_events.values()
                     if e["idempotency_key"] == idempotency_key), None)

    def insert_gate_event(self, conn, channel_id, idempotency_key, permit_id, outcome, refusal):
        self._event_seq += 1
        row = {"id": self._event_seq, "channel_id": channel_id,
               "idempotency_key": idempotency_key, "permit_id": permit_id,
               "outcome": outcome, "refusal": refusal, "replayed": False}
        self.gate_events[self._event_seq] = row
        return row

    def mark_replayed(self, conn, event_id):
        self.gate_events[event_id]["replayed"] = True
        return self.gate_events[event_id]


def make_model(*, rain_max=180, wind_coef=10.0):
    # estimate = intercept + 1.0*rain + wind_coef*wind (centres 0, scales 1).
    return {
        "feature_order": ["slope_deg", "rain_mm_h", "crosswind_m_s", "slope_x_rain"],
        "centers": [0, 0, 0, 0],
        "scales": [1, 1, 1, 1],
        "coefficients": [0, 1.0, wind_coef, 0],
        "intercept_mm": 100,
        "training_limits": {
            "slope_deg": [3, 40], "rain_mm_h": [3, rain_max], "crosswind_m_s": [-12, 12],
        },
        "holdout_p90_absolute_error_mm": 20,
    }


SPAN = {"id": 7, "lip_projection_mm": 480, "pedestrian_line_mm": 1120, "clearance_mm": 90}
GUARD = 1120 - 90  # 1030 mm


def slot(rain_low, rain_high, wind_low, wind_high, *, start=None, end=None):
    now = datetime.now(UTC)
    return ForecastSlot(
        starts_at=start or (now - timedelta(hours=1)),
        ends_at=end or (now + timedelta(hours=3)),
        rain_low_mm_h=rain_low, rain_high_mm_h=rain_high,
        wind_low_m_s=wind_low, wind_high_m_s=wind_high,
    )


@pytest.fixture
def harness(monkeypatch):
    book = FakePassageBook()
    conn = FakeConn()
    channel = book.reset({"channel_code": "MARKET-1", "span_id": 7,
                          "calibration_id": 3, "slope_deg": 26, "gate_status": "closed"})
    monkeypatch.setattr(passage_control, "passage_book", book)
    monkeypatch.setattr(passage_control, "arcade_book",
                        type("Arc", (), {"span": staticmethod(lambda c, sid, lock=False: SPAN)}))
    monkeypatch.setattr(passage_control, "calibration",
                        lambda c, cid: {"job_status": "succeeded", "model": make_model()})
    return book, conn, channel


def test_valid_forecast_opens_gate_and_issues_permit(harness):
    book, conn, channel = harness
    form = ForecastRevision(slots=[slot(10, 90, -2, 2)])

    result = passage_control.submit_forecast(conn, channel["id"], form)

    assert result["permit"]["decision"] == "valid"
    assert result["revision"]["recalc_status"] == "committed"
    assert book.channel(conn, channel["id"])["gate_status"] == "open"
    # estimate 100 + 90 + 10*2 = 210 -> predicted 690 -> upper 710, inside the 1030 guard.
    assert result["slots"][0]["estimated_upper_mm"] == 710
    assert result["slots"][0]["out_of_range"] is None
    assert book.active_permit(conn, channel["id"])["decision"] == "valid"


def test_wind_interval_uses_largest_magnitude_for_worst_case(harness):
    book, conn, channel = harness
    # -5 has a larger magnitude than +2, so the worst wind is -5 -> estimate 100+30-50=80.
    form = ForecastRevision(slots=[slot(10, 30, -5, 2)])
    result = passage_control.submit_forecast(conn, channel["id"], form)
    assert result["slots"][0]["worst_wind_m_s"] == -5
    assert result["slots"][0]["estimated_upper_mm"] == 480 + 80 + 20  # 580


def test_rain_outside_curve_range_closes_channel(harness):
    book, conn, channel = harness
    form = ForecastRevision(slots=[slot(10, 200, -2, 2)])  # rain max 200 > trained 180

    result = passage_control.submit_forecast(conn, channel["id"], form)

    assert result["permit"]["decision"] == "closed"
    assert "rain_mm_h" in result["permit"]["reason"]
    assert result["slots"][0]["predicted_from_wall_mm"] is None
    assert book.channel(conn, channel["id"])["gate_status"] == "closed"


def test_upper_bound_crossing_protection_line_closes_channel(monkeypatch):
    book = FakePassageBook()
    conn = FakeConn()
    channel = book.reset({"channel_code": "MARKET-2", "span_id": 7,
                          "calibration_id": 3, "slope_deg": 26, "gate_status": "closed"})
    monkeypatch.setattr(passage_control, "passage_book", book)
    monkeypatch.setattr(passage_control, "arcade_book",
                        type("Arc", (), {"span": staticmethod(lambda c, sid, lock=False: SPAN)}))
    # Strong wind coefficient pushes the upper bound past the 1030 mm guard.
    monkeypatch.setattr(passage_control, "calibration",
                        lambda c, cid: {"job_status": "succeeded",
                                        "model": make_model(wind_coef=100.0)})
    form = ForecastRevision(slots=[slot(10, 90, -2, 5)])  # 100+90+500=690 -> upper 1190 > 1030

    result = passage_control.submit_forecast(conn, channel["id"], form)

    assert result["permit"]["decision"] == "closed"
    assert "protection line" in result["permit"]["reason"]
    assert book.channel(conn, channel["id"])["gate_status"] == "closed"


def test_new_forecast_revokes_old_permit_before_recompute(harness):
    book, conn, channel = harness
    first = passage_control.submit_forecast(conn, channel["id"], ForecastRevision(slots=[slot(10, 30, 0, 1)]))
    first_permit_id = first["permit"]["id"]
    assert book.active_permit(conn, channel["id"])["id"] == first_permit_id

    second = passage_control.submit_forecast(
        conn, channel["id"], ForecastRevision(slots=[slot(10, 40, 0, 1)])
    )

    # The old permit is superseded and a single new active permit stands.
    assert book.permits[first_permit_id]["superseded_by"] is not None
    assert second["revision"]["revision"] == 2
    assert second["revoked_permit_ids"] == [first_permit_id]
    assert book.active_permit(conn, channel["id"])["id"] == second["permit"]["id"]
    # The transient advisory permit was itself superseded by the committed decision.
    advisory = [p for p in book.permits.values() if p["decision"] == "advisory"]
    assert advisory and all(p["superseded_by"] is not None for p in advisory)


def test_gate_open_then_idempotent_retry_returns_same_result(harness):
    book, conn, channel = harness
    passage_control.submit_forecast(conn, channel["id"], ForecastRevision(slots=[slot(10, 30, 0, 1)]))

    first = passage_control.open_gate(conn, channel["id"], "key-001")
    assert first["outcome"] == "opened" and first["replayed"] is False

    retry = passage_control.open_gate(conn, channel["id"], "key-001")
    assert retry["outcome"] == "opened" and retry["replayed"] is True
    # No duplicate gate registration: only one event row exists for the key.
    assert sum(1 for e in book.gate_events.values() if e["idempotency_key"] == "key-001") == 1


def test_expired_permit_is_refused_at_the_gate(harness):
    book, conn, channel = harness
    now = datetime.now(UTC)
    form = ForecastRevision(slots=[
        slot(10, 30, 0, 1, start=now - timedelta(hours=5), end=now - timedelta(hours=1))
    ])
    passage_control.submit_forecast(conn, channel["id"], form)

    verdict = passage_control.open_gate(conn, channel["id"], "key-expired")
    assert verdict["outcome"] == "refused"
    assert "expired" in verdict["refusal"]
    assert verdict["gate_event"]["permit_id"] is None


def test_advisory_permit_refuses_gate_until_recalc(harness):
    book, conn, channel = harness
    # Simulate a forecast whose recompute never finished: leave an advisory permit active.
    book_revision(book, conn, channel)
    book.set_gate(conn, channel["id"], "closed")

    verdict = passage_control.open_gate(conn, channel["id"], "key-advisory")
    assert verdict["outcome"] == "refused"
    assert "recompute" in verdict["refusal"]


def book_revision(book, conn, channel):
    revision = book.insert_revision(conn, channel["id"], 1, datetime.now(UTC), "advisory")
    book.insert_permit(conn, channel["id"], revision, "advisory",
                       datetime.now(UTC), datetime.now(UTC) + timedelta(hours=1),
                       None, None, passage_control.ADVISORY_REASON)
    return revision


def test_recalc_replaces_slots_and_commits_decision(harness):
    book, conn, channel = harness
    revision = book_revision(book, conn, channel)
    # Seed the advisory revision with one raw slot, mirroring the booking step.
    book.clear_slots(conn, revision["id"])
    raw = slot(10, 50, 0, 2)
    book.insert_slot(conn, revision["id"], 1, raw, None, None, None, None, None)

    result = passage_control.recalc(conn, channel["id"])

    assert result["recomputed"] is True
    assert result["revision"]["recalc_status"] == "committed"
    assert result["permit"]["decision"] == "valid"
    assert len(book.slots(conn, revision["id"])) == 1  # replaced, not duplicated
    assert book.channel(conn, channel["id"])["gate_status"] == "open"

    # A second recalc on a committed revision is a no-op.
    again = passage_control.recalc(conn, channel["id"])
    assert again["recomputed"] is False


def test_distinct_idempotency_keys_register_separate_openings(harness):
    book, conn, channel = harness
    passage_control.submit_forecast(conn, channel["id"], ForecastRevision(slots=[slot(10, 30, 0, 1)]))
    passage_control.open_gate(conn, channel["id"], "key-a")
    passage_control.open_gate(conn, channel["id"], "key-b")
    assert len(book.gate_events) == 2
