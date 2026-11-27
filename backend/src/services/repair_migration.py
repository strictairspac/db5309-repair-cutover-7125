"""PostgreSQL transactions for one isolated repair-time migration rehearsal."""

import json
from uuid import uuid4

from sqlalchemy import text


def fold_state(base, arrived, new_seqs):
    """Replay arrived change events over the snapshot base under the original revision rules.

    Returns the recomputed (revision, legacy_hours) state, or None when the ticket lost
    every source, plus the consumption outcome of each arrived event whose seq is in
    new_seqs, recorded as (status, observed_revision).
    """
    current = base
    outcomes = {}
    for event in arrived:
        if current is None or event["revision"] > current[0]:
            current = (event["revision"], event["legacy_hours"])
            status = "双写已消费"
        elif event["revision"] < current[0]:
            status = "过期已消费"
        elif event["legacy_hours"] == current[1]:
            status = "重复已消费"
        else:
            status = "同版冲突"
        if event["seq"] in new_seqs:
            outcomes[event["seq"]] = (status, current[0])
    return current, outcomes


class RepairMigration:
    def __init__(self, engine):
        self.engine = engine
        self.schema = f"gb5309_{uuid4().hex}"
        self.orders = f"{self.schema}.repair_orders"
        self.snapshot = f"{self.schema}.order_snapshot"
        self.events = f"{self.schema}.change_events"
        self.corrections = f"{self.schema}.sheet_corrections"
        self.to_ticks = f"{self.schema}.to_ticks"

    def install(self, orders, events, corrections):
        with self.engine.begin() as conn:
            conn.execute(text(f"CREATE SCHEMA {self.schema}"))
            conn.execute(text(f"""
                CREATE TABLE {self.orders} (
                    ticket text COLLATE "C" PRIMARY KEY,
                    legacy_hours numeric NOT NULL CHECK (legacy_hours BETWEEN 0 AND 168),
                    revision integer NOT NULL CHECK (revision > 0)
                )
            """))
            if orders:
                conn.execute(text(f"""
                    INSERT INTO {self.orders} (ticket, legacy_hours, revision)
                    VALUES (:ticket, CAST(:legacy_hours AS numeric), :revision)
                """), orders)
            # An immutable copy of the intake snapshot, the base for recomputing sheet swaps.
            conn.execute(text(f"""
                CREATE TABLE {self.snapshot} AS
                SELECT ticket, legacy_hours, revision FROM {self.orders}
            """))
            conn.execute(text(f"""
                ALTER TABLE {self.orders}
                    ADD COLUMN shadow_ticks integer CHECK (shadow_ticks BETWEEN 0 AND 672),
                    ADD COLUMN shadow_revision integer CHECK (shadow_revision > 0),
                    ADD CHECK ((shadow_ticks IS NULL) = (shadow_revision IS NULL))
            """))
            # An exact quarter-hour conversion. Casting an inexact numeric to integer would round it.
            conn.execute(text(f"""
                CREATE FUNCTION {self.to_ticks}(hours numeric) RETURNS integer
                LANGUAGE sql IMMUTABLE STRICT AS $$
                    SELECT CASE WHEN mod(hours * 4, 1) = 0 THEN (hours * 4)::integer END
                $$
            """))
            conn.execute(text(f"""
                CREATE FUNCTION {self.schema}.dual_write() RETURNS trigger
                LANGUAGE plpgsql AS $$
                BEGIN
                    NEW.shadow_ticks := {self.to_ticks}(NEW.legacy_hours);
                    NEW.shadow_revision := CASE WHEN NEW.shadow_ticks IS NOT NULL THEN NEW.revision END;
                    RETURN NEW;
                END;
                $$
            """))
            conn.execute(text(f"""
                CREATE TRIGGER dual_write
                BEFORE INSERT OR UPDATE OF legacy_hours, revision ON {self.orders}
                FOR EACH ROW EXECUTE FUNCTION {self.schema}.dual_write()
            """))
            conn.execute(text(f"""
                CREATE TABLE {self.events} (
                    seq integer PRIMARY KEY,
                    sheet text NOT NULL,
                    after_batch integer NOT NULL CHECK (after_batch >= 0),
                    ticket text NOT NULL,
                    legacy_hours numeric NOT NULL CHECK (legacy_hours BETWEEN 0 AND 168),
                    revision integer NOT NULL CHECK (revision > 0),
                    status text NOT NULL DEFAULT '待消费',
                    observed_revision integer
                )
            """))
            conn.execute(text(f"""
                CREATE INDEX change_events_pending ON {self.events} (after_batch, seq)
                WHERE status = '待消费'
            """))
            if events:
                conn.execute(text(f"""
                    INSERT INTO {self.events} (seq, sheet, after_batch, ticket, legacy_hours, revision)
                    VALUES (:seq, :sheet, :after_batch, :ticket, CAST(:legacy_hours AS numeric), :revision)
                """), [{**event, "seq": seq} for seq, event in enumerate(events, 1)])
            conn.execute(text(f"""
                CREATE TABLE {self.corrections} (
                    seq integer PRIMARY KEY,
                    sheet text NOT NULL,
                    credential text NOT NULL,
                    after_batch integer NOT NULL CHECK (after_batch >= 0),
                    entries jsonb NOT NULL,
                    status text NOT NULL DEFAULT '待换单',
                    removed_events integer,
                    inserted_events integer,
                    recomputed_tickets integer,
                    exited_tickets jsonb
                )
            """))
            if corrections:
                conn.execute(text(f"""
                    INSERT INTO {self.corrections} (seq, sheet, credential, after_batch, entries)
                    VALUES (:seq, :sheet, :credential, :after_batch, CAST(:entries AS jsonb))
                """), [{"seq": seq, "sheet": row["sheet"], "credential": row["credential"],
                        "after_batch": row["after_batch"], "entries": json.dumps(row["entries"])}
                       for seq, row in enumerate(corrections, 1)])

    def replay(self, batch_no):
        # The legacy update, the trigger's shadow write, and event acknowledgement commit together.
        with self.engine.begin() as conn:
            events = conn.execute(text(f"""
                SELECT seq, ticket, legacy_hours, revision
                FROM {self.events}
                WHERE after_batch = :batch AND status = '待消费'
                ORDER BY seq FOR UPDATE
            """), {"batch": batch_no}).mappings().all()
            for event in events:
                revision = conn.execute(text(f"""
                    INSERT INTO {self.orders} AS target (ticket, legacy_hours, revision)
                    VALUES (:ticket, :legacy_hours, :revision)
                    ON CONFLICT (ticket) DO UPDATE
                    SET legacy_hours = EXCLUDED.legacy_hours, revision = EXCLUDED.revision
                    WHERE target.revision < EXCLUDED.revision
                    RETURNING revision
                """), event).scalar_one_or_none()
                status = "双写已消费"
                if revision is None:
                    revision, same_hours = conn.execute(text(f"""
                        SELECT revision, legacy_hours = :legacy_hours FROM {self.orders}
                        WHERE ticket = :ticket
                    """), event).one()
                    if revision > event["revision"]:
                        status = "过期已消费"
                    else:
                        status = "重复已消费" if same_hours else "同版冲突"
                conn.execute(text(f"""
                    UPDATE {self.events} SET status = :status, observed_revision = :revision
                    WHERE seq = :seq
                """), {"status": status, "revision": revision, "seq": event["seq"]})

    def correct(self, batch_no):
        # Each correction commits or rolls back as a whole, so acceptance only ever sees
        # the complete old sheet or the complete new sheet, never a mix.
        with self.engine.connect() as conn:
            due = conn.execute(text(f"""
                SELECT seq, sheet, credential, entries::text AS entries
                FROM {self.corrections}
                WHERE after_batch = :batch AND status = '待换单' ORDER BY seq
            """), {"batch": batch_no}).mappings().all()
        for correction in due:
            with self.engine.begin() as conn:
                self.apply_correction(conn, correction, batch_no)

    def apply_correction(self, conn, correction, batch_no):
        reapplied = conn.execute(text(f"""
            SELECT seq FROM {self.corrections}
            WHERE credential = :credential AND status = '已换单'
        """), {"credential": correction["credential"]}).first()
        if reapplied is not None:
            # A retried credential is acknowledged without touching the sheet again.
            conn.execute(text(f"""
                UPDATE {self.corrections} SET status = '重复凭据' WHERE seq = :seq
            """), {"seq": correction["seq"]})
            return
        old = conn.execute(text(f"""
            SELECT seq, after_batch, ticket FROM {self.events}
            WHERE sheet = :sheet ORDER BY seq FOR UPDATE
        """), {"sheet": correction["sheet"]}).mappings().all()
        if not old:
            raise ValueError(f"交接号 {correction['sheet']} 没有可替换的改时单")
        # The resubmitted sheet keeps the arrival position of the sheet it replaces.
        position = old[0]["after_batch"]
        conn.execute(text(f"DELETE FROM {self.events} WHERE sheet = :sheet"),
                     {"sheet": correction["sheet"]})
        first = conn.execute(text(f"SELECT COALESCE(MAX(seq), 0) + 1 FROM {self.events}")).scalar_one()
        entries = json.loads(correction["entries"])
        rows = [{"seq": first + offset, "sheet": correction["sheet"], "after_batch": position,
                 "ticket": entry["ticket"], "legacy_hours": entry["legacy_hours"],
                 "revision": entry["revision"]}
                for offset, entry in enumerate(entries)]
        conn.execute(text(f"""
            INSERT INTO {self.events} (seq, sheet, after_batch, ticket, legacy_hours, revision)
            VALUES (:seq, :sheet, :after_batch, :ticket, CAST(:legacy_hours AS numeric), :revision)
        """), rows)
        new_seqs = {row["seq"] for row in rows}
        affected = sorted({row["ticket"] for row in old} | {row["ticket"] for row in rows})
        exited = []
        for ticket in affected:
            base = conn.execute(text(f"""
                SELECT legacy_hours, revision FROM {self.snapshot} WHERE ticket = :ticket
            """), {"ticket": ticket}).mappings().first()
            # Confirmed changes from other sheets stay live and join the recomputation.
            arrived = conn.execute(text(f"""
                SELECT seq, legacy_hours, revision FROM {self.events}
                WHERE ticket = :ticket AND after_batch <= :point ORDER BY after_batch, seq
            """), {"ticket": ticket, "point": batch_no}).mappings().all()
            current, outcomes = fold_state(
                None if base is None else (base["revision"], base["legacy_hours"]), arrived, new_seqs)
            for seq, (status, observed) in outcomes.items():
                conn.execute(text(f"""
                    UPDATE {self.events} SET status = :status, observed_revision = :observed
                    WHERE seq = :seq
                """), {"status": status, "observed": observed, "seq": seq})
            if current is None:
                # The order lost every source and leaves the acceptance scope.
                if conn.execute(text(f"DELETE FROM {self.orders} WHERE ticket = :ticket"),
                                {"ticket": ticket}).rowcount:
                    exited.append(ticket)
            else:
                conn.execute(text(f"""
                    INSERT INTO {self.orders} AS target (ticket, legacy_hours, revision)
                    VALUES (:ticket, CAST(:legacy_hours AS numeric), :revision)
                    ON CONFLICT (ticket) DO UPDATE
                    SET legacy_hours = EXCLUDED.legacy_hours, revision = EXCLUDED.revision
                    WHERE target.legacy_hours IS DISTINCT FROM EXCLUDED.legacy_hours
                       OR target.revision IS DISTINCT FROM EXCLUDED.revision
                """), {"ticket": ticket, "legacy_hours": str(current[1]), "revision": current[0]})
        conn.execute(text(f"""
            UPDATE {self.corrections}
            SET status = '已换单', removed_events = :removed, inserted_events = :inserted,
                recomputed_tickets = :recomputed, exited_tickets = CAST(:exited AS jsonb)
            WHERE seq = :seq
        """), {"removed": len(old), "inserted": len(rows), "recomputed": len(affected),
               "exited": json.dumps(exited), "seq": correction["seq"]})

    def backfill(self, cursor, batch_size, batch_no, replay_due, correct_due):
        with self.engine.connect().execution_options(isolation_level="READ COMMITTED") as conn, conn.begin():
            snapshot = conn.execute(text(f"""
                SELECT ticket, revision, {self.to_ticks}(legacy_hours) AS ticks,
                       shadow_revision IS NULL OR shadow_revision < revision AS needs_backfill
                FROM {self.orders}
                WHERE ticket > :cursor ORDER BY ticket LIMIT :batch_size
            """), {"cursor": cursor, "batch_size": batch_size}).mappings().all()
            if not snapshot:
                return None
            # No row locks are held by the snapshot. Replay and corrections commit separately.
            if replay_due:
                self.replay(batch_no)
            if correct_due:
                self.correct(batch_no)
            candidates = [dict(row) for row in snapshot if row["ticks"] is not None and row["needs_backfill"]]
            written = self.write_snapshot(conn, candidates)
            races = self.race_evidence(conn, batch_no, [row for row in candidates if row["ticket"] not in written])
            return {
                "批次": batch_no,
                "起始工单": snapshot[0]["ticket"],
                "最后工单": snapshot[-1]["ticket"],
                "扫描工单": len(snapshot),
                "回填写入": len(written),
                "竞态拦截": len(races),
                "快照不可转换": sum(row["ticks"] is None for row in snapshot),
                "快照已同步": sum(row["ticks"] is not None and not row["needs_backfill"] for row in snapshot),
            }, races

    def write_snapshot(self, conn, candidates):
        if not candidates:
            return set()
        return set(conn.execute(text(f"""
            UPDATE {self.orders} AS target
            SET shadow_ticks = snapshot.ticks, shadow_revision = snapshot.revision
            FROM jsonb_to_recordset(CAST(:snapshot AS jsonb)) AS snapshot(ticket text, revision integer, ticks integer)
            WHERE target.ticket = snapshot.ticket AND target.revision = snapshot.revision
              AND (target.shadow_revision IS NULL OR target.shadow_revision < snapshot.revision)
            RETURNING target.ticket
        """), {"snapshot": json.dumps(candidates)}).scalars())

    def race_evidence(self, conn, batch_no, skipped):
        if not skipped:
            return []
        current = conn.execute(text(f"""
            SELECT ticket, revision, shadow_ticks, shadow_revision FROM {self.orders}
            WHERE ticket = ANY(CAST(:tickets AS text[]))
        """), {"tickets": [row["ticket"] for row in skipped]}).mappings()
        by_ticket = {row["ticket"]: row for row in current}
        evidence = []
        for row in skipped:
            # A correction may have swapped or removed the ticket after the snapshot.
            present = by_ticket.get(row["ticket"])
            evidence.append({
                "批次": batch_no,
                "工单号": row["ticket"],
                "快照版次": row["revision"],
                "快照刻度": row["ticks"],
                "更新行数": 0,
                "当前版次": present["revision"] if present else None,
                "影子版次": present["shadow_revision"] if present else None,
                "保留刻度": present["shadow_ticks"] if present else None,
            })
        return evidence

    def read_gate(self):
        # Check the source, shadow, event queue and correction ledger against a single committed snapshot.
        with self.engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn, conn.begin():
            orders = conn.execute(text(f"""
                SELECT ticket, legacy_hours::text AS legacy_hours, revision, shadow_ticks, shadow_revision,
                    CASE
                        WHEN mod(legacy_hours, 0.25) <> 0 THEN '不可转换'
                        WHEN shadow_ticks IS NULL THEN '待回填'
                        WHEN shadow_revision IS DISTINCT FROM revision THEN '版次不一致'
                        WHEN shadow_ticks * 0.25 <> legacy_hours THEN '刻度不一致'
                        ELSE '一致'
                    END AS status
                FROM {self.orders} ORDER BY ticket
            """)).mappings().all()
            events = conn.execute(text(f"""
                SELECT seq, sheet, after_batch, ticket, legacy_hours::text AS legacy_hours,
                       revision, status, observed_revision
                FROM {self.events} ORDER BY seq
            """)).mappings().all()
            corrections = conn.execute(text(f"""
                SELECT seq, sheet, credential, after_batch, status, removed_events, inserted_events,
                       recomputed_tickets, exited_tickets::text AS exited_tickets
                FROM {self.corrections} ORDER BY seq
            """)).mappings().all()
            return orders, events, corrections

    def close(self):
        with self.engine.begin() as conn:
            conn.execute(text(f"DROP SCHEMA {self.schema} CASCADE"))
