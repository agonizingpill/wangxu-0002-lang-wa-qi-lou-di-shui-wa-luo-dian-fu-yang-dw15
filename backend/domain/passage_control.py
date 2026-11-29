"""Recompute passage permits from forecast intervals and enforce gate idempotency."""
from datetime import datetime, timezone

from core.errors import DomainError
from domain import arcade_book, passage_book
from domain.calibrations import calibration
from domain.drip_curve import predict_mm
from domain.fitting import limit_mm

ADVISORY_REASON = "New forecast took effect; the passage stays closed until the recompute finishes"


def _signed_model(conn, channel_row):
    """A channel may only run on the curve of a completed, signed installation."""
    span = arcade_book.span(conn, channel_row["span_id"])
    selected = calibration(conn, channel_row["calibration_id"])
    if selected["job_status"] != "succeeded" or selected["model"] is None:
        raise DomainError(409, "Choose a completed tile calibration for the channel")
    signed = conn.execute(
        "SELECT 1 FROM span_trials WHERE span_id=%s AND status='signed' LIMIT 1",
        (channel_row["span_id"],),
    ).fetchone()
    if signed is None:
        raise DomainError(409, "The arcade span needs a signed installation before opening a channel")
    return span, selected["model"]


def _worst_wind(low, high):
    """Largest crosswind magnitude, keeping the sign that drives the drip toward the street."""
    return high if abs(high) >= abs(low) else low


def evaluate_revision(conn, channel_row, revision_row, slots):
    """Upper landing bound per slot and the worst-case bound over the whole forecast."""
    span, model = _signed_model(conn, channel_row)
    guard = limit_mm(span)
    results = []
    worst_upper = None
    for index, slot in enumerate(slots, start=1):
        worst_rain = slot.rain_high_mm_h
        worst_wind = _worst_wind(slot.wind_low_m_s, slot.wind_high_m_s)
        predicted = upper = None
        out_of_range = None
        weather = {
            "slope_deg": channel_row["slope_deg"],
            "rain_mm_h": worst_rain,
            "crosswind_m_s": worst_wind,
        }
        try:
            distance = predict_mm(model, weather)
            predicted = round(span["lip_projection_mm"] + distance, 2)
            upper = round(predicted + model["holdout_p90_absolute_error_mm"], 2)
            worst_upper = upper if worst_upper is None else max(worst_upper, upper)
            if upper > guard:
                out_of_range = "Upper landing bound crosses the protection line"
        except DomainError as exc:
            out_of_range = exc.detail
        results.append(
            passage_book.insert_slot(
                conn, revision_row["id"], index, slot,
                worst_rain, worst_wind, predicted, upper, out_of_range,
            )
        )
    return guard, results, worst_upper


def submit_forecast(conn, channel_id, form):
    """Atomically book a revision, revoke the standing permit and recompute the decision."""
    passage_book.lock_channel(conn, channel_id, passage_book.FORECAST_LOCK)
    channel_row = passage_book.channel(conn, channel_id, lock=True)
    # Fail fast on an unusable signed curve before the new forecast is booked.
    _signed_model(conn, channel_row)
    previous = passage_book.last_revision(conn, channel_id)
    issued_at = form.issued_at or datetime.now(timezone.utc)
    revision_no = (previous["revision"] + 1) if previous else 1

    # A new forecast takes effect immediately: close first, mark the new revision advisory,
    # and revoke the previous permit before any recomputation runs.
    revision_row = passage_book.insert_revision(conn, channel_id, revision_no, issued_at, "advisory")
    advisory = passage_book.insert_permit(
        conn, channel_id, revision_row, "advisory",
        form.slots[0].starts_at, form.slots[-1].ends_at, None, None, ADVISORY_REASON,
    )
    revoked = passage_book.supersede_active_permit(conn, channel_id, advisory["id"])
    passage_book.set_gate(conn, channel_id, "closed")

    guard, slot_rows, worst_upper = evaluate_revision(conn, channel_row, revision_row, form.slots)
    valid_from = form.slots[0].starts_at
    valid_to = form.slots[-1].ends_at
    reason = next((row["out_of_range"] for row in slot_rows if row["out_of_range"]), None)
    decision = "closed" if reason else "valid"

    final_permit = passage_book.insert_permit(
        conn, channel_id, revision_row, decision, valid_from, valid_to, worst_upper, guard, reason,
    )
    passage_book.supersede_active_permit(conn, channel_id, final_permit["id"])
    passage_book.mark_revision_committed(conn, revision_row["id"])
    if decision == "valid":
        passage_book.set_gate(conn, channel_id, "open")
    return {
        "channel": passage_book.channel(conn, channel_id),
        "revision": passage_book.revision(conn, revision_row["id"]),
        "permit": final_permit,
        "slots": slot_rows,
        "revoked_permit_ids": [row["id"] for row in revoked],
    }


def recalc(conn, channel_id):
    """Recompute the latest forecast when an advisory revision is still pending."""
    passage_book.lock_channel(conn, channel_id, passage_book.FORECAST_LOCK)
    channel_row = passage_book.channel(conn, channel_id, lock=True)
    latest = passage_book.last_revision(conn, channel_id, lock=True)
    if latest is None:
        raise DomainError(404, "No forecast revision has been booked for this channel")
    if latest["recalc_status"] == "committed":
        return {
            "channel": channel_row, "revision": latest,
            "permit": passage_book.active_permit(conn, channel_id),
            "slots": passage_book.slots(conn, latest["id"]), "recomputed": False,
        }

    stored = passage_book.slots(conn, latest["id"])
    passage_book.clear_slots(conn, latest["id"])
    forms = [_SlotView(row) for row in stored]
    guard, new_slots, worst_upper = evaluate_revision(conn, channel_row, latest, forms)
    reason = next((row["out_of_range"] for row in new_slots if row["out_of_range"]), None)
    decision = "closed" if reason else "valid"
    permit = passage_book.insert_permit(
        conn, channel_id, latest, decision, stored[0]["starts_at"], stored[-1]["ends_at"],
        worst_upper, guard, reason,
    )
    passage_book.supersede_active_permit(conn, channel_id, permit["id"])
    passage_book.mark_revision_committed(conn, latest["id"])
    if decision == "valid":
        passage_book.set_gate(conn, channel_id, "open")
    return {"channel": passage_book.channel(conn, channel_id), "revision": latest,
            "permit": permit, "slots": new_slots, "recomputed": True}


class _SlotView:
    """Adapt a stored forecast_slots row to the slot contract used by evaluate_revision."""

    def __init__(self, row):
        self.starts_at = row["starts_at"]
        self.ends_at = row["ends_at"]
        self.rain_low_mm_h = row["rain_low_mm_h"]
        self.rain_high_mm_h = row["rain_high_mm_h"]
        self.wind_low_m_s = row["wind_low_m_s"]
        self.wind_high_m_s = row["wind_high_m_s"]


def open_gate(conn, channel_id, idempotency_key):
    """Validate the standing permit at the gate; retries replay the original verdict."""
    passage_book.lock_channel(conn, channel_id)
    channel_row = passage_book.channel(conn, channel_id, lock=True)

    existing = passage_book.get_gate_event(conn, idempotency_key)
    if existing is not None:
        replayed = passage_book.mark_replayed(conn, existing["id"])
        return {"outcome": existing["outcome"], "refusal": existing["refusal"],
                "gate_event": replayed, "replayed": True}

    now = datetime.now(timezone.utc)
    permit = passage_book.active_permit(conn, channel_id)
    refusal = None
    if permit is None:
        refusal = "No active passage permit"
    elif permit["decision"] != "valid":
        refusal = permit["reason"] or "The passage permit does not allow opening"
    elif not (permit["valid_from"] <= now <= permit["valid_to"]):
        refusal = "The passage permit has expired"
    elif channel_row["gate_status"] != "open":
        refusal = "The passage is currently closed"

    outcome = "refused" if refusal else "opened"
    event = passage_book.insert_gate_event(
        conn, channel_id, idempotency_key,
        None if refusal else permit["id"], outcome, refusal,
    )
    return {"outcome": outcome, "refusal": refusal, "gate_event": event,
            "replayed": False, "permit": None if refusal else permit}
