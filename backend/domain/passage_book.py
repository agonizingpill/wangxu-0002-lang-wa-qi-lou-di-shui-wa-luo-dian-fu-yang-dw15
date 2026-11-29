"""Storage rules for market passage channels, forecast revisions and permits."""
from core.errors import DomainError

# Two-key advisory lock namespaces (first key) used to serialise channel writes.
CHANNEL_LOCK = 912001
FORECAST_LOCK = 912002


def lock_channel(conn, channel_id, namespace=CHANNEL_LOCK):
    conn.execute("SELECT pg_advisory_xact_lock(%s, %s)", (namespace, channel_id))


def channel(conn, channel_id, *, lock=False):
    lock_clause = " FOR UPDATE" if lock else ""
    row = conn.execute("SELECT * FROM passage_channels WHERE id=%s" + lock_clause, (channel_id,)).fetchone()
    if row is None:
        raise DomainError(404, "Passage channel not found")
    return row


def add_channel(conn, form):
    return conn.execute(
        """
        INSERT INTO passage_channels(channel_code, span_id, calibration_id, slope_deg)
        VALUES (%(channel_code)s,%(span_id)s,%(calibration_id)s,%(slope_deg)s) RETURNING *
        """,
        form.model_dump(),
    ).fetchone()


def list_channels(conn, offset, limit):
    return conn.execute(
        """
        SELECT c.*, p.revision AS latest_revision, p.recalc_status AS latest_recalc_status,
               m.decision AS latest_decision, m.valid_to AS permit_valid_to
        FROM passage_channels c
        LEFT JOIN LATERAL (
            SELECT id, revision, recalc_status FROM forecast_revisions
            WHERE channel_id=c.id ORDER BY revision DESC LIMIT 1
        ) p ON true
        LEFT JOIN passage_permits m ON m.forecast_revision_id=p.id
        ORDER BY c.channel_code LIMIT %s OFFSET %s
        """,
        (limit, offset),
    ).fetchall()


def last_revision(conn, channel_id, *, lock=False):
    lock_clause = " FOR UPDATE" if lock else ""
    return conn.execute(
        "SELECT * FROM forecast_revisions WHERE channel_id=%s ORDER BY revision DESC LIMIT 1" + lock_clause,
        (channel_id,),
    ).fetchone()


def insert_revision(conn, channel_id, revision, issued_at, recalc_status):
    return conn.execute(
        """
        INSERT INTO forecast_revisions(channel_id, revision, issued_at, recalc_status)
        VALUES (%s,%s,%s,%s) RETURNING *
        """,
        (channel_id, revision, issued_at, recalc_status),
    ).fetchone()


def mark_revision_committed(conn, revision_id):
    return conn.execute(
        "UPDATE forecast_revisions SET recalc_status='committed' WHERE id=%s RETURNING *",
        (revision_id,),
    ).fetchone()


def insert_slot(conn, revision_id, index, slot, worst_rain, worst_wind, predicted, upper, out_of_range):
    return conn.execute(
        """
        INSERT INTO forecast_slots(revision_id, slot_index, starts_at, ends_at,
                                   rain_low_mm_h, rain_high_mm_h, wind_low_m_s, wind_high_m_s,
                                   worst_rain_mm_h, worst_wind_m_s,
                                   predicted_from_wall_mm, estimated_upper_mm, out_of_range)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *
        """,
        (
            revision_id, index, slot.starts_at, slot.ends_at,
            slot.rain_low_mm_h, slot.rain_high_mm_h, slot.wind_low_m_s, slot.wind_high_m_s,
            worst_rain, worst_wind, predicted, upper, out_of_range,
        ),
    ).fetchone()


def slots(conn, revision_id):
    return conn.execute(
        "SELECT * FROM forecast_slots WHERE revision_id=%s ORDER BY slot_index", (revision_id,)
    ).fetchall()


def clear_slots(conn, revision_id):
    conn.execute("DELETE FROM forecast_slots WHERE revision_id=%s", (revision_id,))


def active_permit(conn, channel_id):
    return conn.execute(
        "SELECT * FROM passage_permits WHERE channel_id=%s AND superseded_by IS NULL",
        (channel_id,),
    ).fetchone()


def permit(conn, permit_id):
    row = conn.execute("SELECT * FROM passage_permits WHERE id=%s", (permit_id,)).fetchone()
    if row is None:
        raise DomainError(404, "Passage permit not found")
    return row


def insert_permit(conn, channel_id, revision_row, decision, valid_from, valid_to,
                  worst_upper, limit, reason):
    return conn.execute(
        """
        INSERT INTO passage_permits(channel_id, forecast_revision_id, revision, decision,
                                    valid_from, valid_to, worst_upper_mm, limit_mm, reason)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *
        """,
        (
            channel_id, revision_row["id"], revision_row["revision"], decision,
            valid_from, valid_to, worst_upper, limit, reason,
        ),
    ).fetchone()


def supersede_active_permit(conn, channel_id, new_permit_id):
    """Revoke the standing permit(s), never the freshly inserted one."""
    return conn.execute(
        """
        UPDATE passage_permits SET superseded_by=%s
        WHERE channel_id=%s AND superseded_by IS NULL AND id <> %s RETURNING id
        """,
        (new_permit_id, channel_id, new_permit_id),
    ).fetchall()


def set_gate(conn, channel_id, gate_status):
    return conn.execute(
        "UPDATE passage_channels SET gate_status=%s WHERE id=%s RETURNING *",
        (gate_status, channel_id),
    ).fetchone()


def get_gate_event(conn, idempotency_key):
    return conn.execute(
        "SELECT * FROM gate_events WHERE idempotency_key=%s", (idempotency_key,)
    ).fetchone()


def insert_gate_event(conn, channel_id, idempotency_key, permit_id, outcome, refusal):
    return conn.execute(
        """
        INSERT INTO gate_events(channel_id, idempotency_key, permit_id, outcome, refusal)
        VALUES (%s,%s,%s,%s,%s) RETURNING *
        """,
        (channel_id, idempotency_key, permit_id, outcome, refusal),
    ).fetchone()


def mark_replayed(conn, event_id):
    return conn.execute(
        "UPDATE gate_events SET replayed=true WHERE id=%s RETURNING *", (event_id,)
    ).fetchone()


def gate_log(conn, channel_id, limit):
    channel(conn, channel_id)
    return conn.execute(
        "SELECT * FROM gate_events WHERE channel_id=%s ORDER BY id DESC LIMIT %s",
        (channel_id, limit),
    ).fetchall()


def revision(conn, revision_id):
    row = conn.execute("SELECT * FROM forecast_revisions WHERE id=%s", (revision_id,)).fetchone()
    if row is None:
        raise DomainError(404, "Forecast revision not found")
    return row
