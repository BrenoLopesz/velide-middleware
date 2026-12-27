"""Serialized, additive synchronization migrations; legacy mappings stay intact."""
import os
import sqlite3
from pathlib import Path

SCHEMA_VERSION = 13


def migrate_sync_schema(conn, path):
    # The version decision belongs inside the write lock. Another first opener
    # may have completed the entire upgrade while this connection was waiting.
    conn.execute("BEGIN IMMEDIATE")
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError("Synchronization database is newer than this application")
        if version == 0:
            if path != ":memory:" and conn.execute("SELECT 1 FROM DeliveryMapping UNION ALL SELECT 1 FROM DeliverymenMapping LIMIT 1").fetchone():
                backup_path = path + ".pre-sync-v1.db"
                if not os.path.exists(backup_path):
                    # A separate reader can back up committed WAL state while
                    # this connection excludes new writers. Backing up through
                    # the connection holding a write transaction would hang.
                    source = sqlite3.connect(Path(path).absolute().as_uri()+"?mode=ro", uri=True)
                    target = sqlite3.connect(backup_path)
                    try:
                        source.backup(target)
                    finally:
                        target.close()
                        source.close()
            conn.execute("""CREATE TABLE IF NOT EXISTS SyncOrders (
                scope TEXT NOT NULL, internal_id TEXT NOT NULL, payload TEXT, request TEXT,
                submission TEXT NOT NULL DEFAULT 'QUEUED', cancellation TEXT NOT NULL DEFAULT 'NONE',
                external_id TEXT, job_id TEXT, attempts INTEGER NOT NULL DEFAULT 0,
                retry_at REAL NOT NULL DEFAULT 0, last_error TEXT, remote_state TEXT,
                PRIMARY KEY(scope,internal_id))""")
            conn.execute("""CREATE TABLE IF NOT EXISTS SyncEffects (
                scope TEXT NOT NULL, internal_id TEXT NOT NULL, effect_key TEXT NOT NULL,
                operation TEXT NOT NULL, payload TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'PENDING',
                attempts INTEGER NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0, last_error TEXT,
                sequence INTEGER PRIMARY KEY AUTOINCREMENT, UNIQUE(scope,internal_id,effect_key))""")
            conn.execute("""CREATE TABLE IF NOT EXISTS SyncSource (
                scope TEXT NOT NULL, source_id TEXT NOT NULL, payload TEXT NOT NULL,
                resolved INTEGER NOT NULL DEFAULT 0,last_error TEXT,PRIMARY KEY(scope,source_id))""")
            conn.execute("CREATE TABLE IF NOT EXISTS SyncCheckpoints(scope TEXT PRIMARY KEY,cursor INTEGER NOT NULL)")
            conn.execute("CREATE INDEX IF NOT EXISTS sync_orders_pending ON SyncOrders(scope,submission,retry_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS sync_effects_pending ON SyncEffects(scope,state,sequence)")
        if version < 2:
            conn.execute("CREATE TABLE IF NOT EXISTS SyncScope(id INTEGER PRIMARY KEY CHECK(id=1),scope TEXT NOT NULL)")
        if version < 3:
            for statement in [
                "ALTER TABLE SyncSource ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0",
                "ALTER TABLE SyncSource ADD COLUMN retry_at REAL NOT NULL DEFAULT 0",
                "ALTER TABLE SyncOrders ADD COLUMN effect_generation INTEGER NOT NULL DEFAULT 0",
                "ALTER TABLE SyncOrders ADD COLUMN effect_authority TEXT",
                "ALTER TABLE SyncOrders ADD COLUMN remote_revision TEXT",
                "ALTER TABLE SyncOrders ADD COLUMN source_review TEXT",
                "ALTER TABLE SyncOrders ADD COLUMN authority_conflict_revision TEXT",
                "ALTER TABLE SyncEffects ADD COLUMN generation INTEGER NOT NULL DEFAULT 0",
                "ALTER TABLE SyncEffects ADD COLUMN observation TEXT",
                "ALTER TABLE SyncEffects ADD COLUMN observed_at TEXT",
                "ALTER TABLE SyncScope ADD COLUMN legacy_store_id TEXT",
                "ALTER TABLE SyncScope ADD COLUMN source_identity TEXT",
                "ALTER TABLE SyncScope ADD COLUMN farmax_branch TEXT",
            ]:
                conn.execute(statement)
            conn.execute("UPDATE SyncEffects SET state='SUPERSEDED',last_error='Fresh authoritative observation required after upgrade' WHERE state='PENDING'")
        if version < 4:
            conn.execute("ALTER TABLE SyncScope ADD COLUMN source_timezone TEXT")
            conn.execute("ALTER TABLE SyncOrders ADD COLUMN source_receipt_raw TEXT")
        if version < 5:
            conn.execute("ALTER TABLE SyncOrders ADD COLUMN add_attempts INTEGER NOT NULL DEFAULT 0")
            conn.execute("ALTER TABLE SyncOrders ADD COLUMN delete_attempts INTEGER NOT NULL DEFAULT 0")
            conn.execute("ALTER TABLE SyncOrders ADD COLUMN farmax_progress TEXT")
            conn.execute("ALTER TABLE SyncOrders ADD COLUMN source_context TEXT")
            conn.execute("UPDATE SyncOrders SET add_attempts=attempts WHERE external_id IS NULL")
            conn.execute("""CREATE TABLE SyncFarmaxEvents (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL,
                internal_id TEXT NOT NULL, evidence TEXT NOT NULL,
                observed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        if version < 6:
            for statement in [
                "ALTER TABLE SyncOrders ADD COLUMN cancellation_request_id TEXT",
                "ALTER TABLE SyncOrders ADD COLUMN cancellation_evidence TEXT",
                "ALTER TABLE SyncOrders ADD COLUMN projection_outcome TEXT",
                "ALTER TABLE SyncOrders ADD COLUMN projection_reason TEXT",
                "ALTER TABLE SyncEffects ADD COLUMN application_id TEXT",
                "ALTER TABLE SyncEffects ADD COLUMN verified_at REAL",
            ]:
                conn.execute(statement)
            conn.execute("""CREATE TABLE SyncCancellationReceipts (
                scope TEXT NOT NULL,internal_id TEXT NOT NULL,request_id TEXT NOT NULL,
                disposition TEXT NOT NULL,evidence TEXT,revision TEXT,
                PRIMARY KEY(scope,internal_id,request_id,disposition))""")
            conn.execute("""CREATE TABLE SyncRemoteFeed (
                scope TEXT PRIMARY KEY,cursor TEXT NOT NULL DEFAULT '0',
                resync_after TEXT,resync_boundary TEXT)""")
            conn.execute("""CREATE TABLE SyncDirtyOrders (
                scope TEXT NOT NULL,internal_id TEXT NOT NULL,revision TEXT NOT NULL,
                invalidation TEXT NOT NULL,queue_position INTEGER NOT NULL,
                retry_at REAL NOT NULL DEFAULT 0,attempts INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(scope,internal_id))""")
            conn.execute("CREATE INDEX sync_dirty_fair ON SyncDirtyOrders(scope,queue_position)")
            # Before request IDs existed, every native cancellation used the
            # server's reserved legacy receipt. Never turn an upgrade retry into
            # a fresh request that can override an already restored delivery.
            conn.execute("""UPDATE SyncOrders SET cancellation_request_id='legacy',
                cancellation_evidence='RECOVERED_UNKNOWN'
                WHERE scope LIKE '%|Farmax|%' AND cancellation<>'NONE'""")
            # Require a fresh authoritative snapshot before using the new writer.
            conn.execute("UPDATE SyncEffects SET state='SUPERSEDED' WHERE scope LIKE '%|Farmax|%'")
            conn.execute("UPDATE SyncOrders SET effect_authority=NULL WHERE scope LIKE '%|Farmax|%'")
        if version < 7:
            conn.execute("ALTER TABLE SyncFarmaxEvents ADD COLUMN repeats INTEGER NOT NULL DEFAULT 0")
            conn.execute("ALTER TABLE SyncFarmaxEvents ADD COLUMN last_seen TEXT")
            conn.execute("CREATE INDEX sync_farmax_latest ON SyncFarmaxEvents(scope,internal_id,sequence)")
        if version < 8:
            conn.execute("ALTER TABLE SyncOrders ADD COLUMN projection_blocker TEXT")
            conn.execute("ALTER TABLE SyncOrders ADD COLUMN projection_since REAL")
        if version < 9:
            from api.address_cases import migrate
            migrate(conn)
        if version < 10:
            from api.source_payload import retained_presale
            for field in ("farmax_episode TEXT", "presale_observed INTEGER NOT NULL DEFAULT 0",
                          "dispatch_state TEXT", "dispatch_reason TEXT", "dispatch_started_at TEXT"):
                conn.execute("ALTER TABLE SyncOrders ADD COLUMN " + field)
            receipts = conn.execute("""SELECT rowid,payload,farmax_progress,source_context FROM SyncOrders
                WHERE scope LIKE '%|Farmax%'""")
            conn.executemany("UPDATE SyncOrders SET presale_observed=1 WHERE rowid=?",
                             [(key,) for key, *raw in receipts if retained_presale(*raw)])
            conn.execute("""CREATE TABLE SyncFarmaxDecisions(
                sequence INTEGER PRIMARY KEY, scope TEXT NOT NULL, internal_id TEXT NOT NULL,
                decision TEXT NOT NULL, evidence TEXT NOT NULL,
                observed_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')))""")
            conn.execute("CREATE INDEX farmax_decisions ON SyncFarmaxDecisions(scope,internal_id,sequence)")
        if version < 11:
            # Keep the ordinary poll and the historical keyset walk independent.
            conn.execute("""CREATE INDEX sync_active ON SyncOrders(scope,internal_id)
                WHERE submission<>'TERMINAL' AND cancellation<>'ACKNOWLEDGED'""")
            conn.execute("""CREATE INDEX sync_history ON SyncOrders(scope,internal_id)
                WHERE external_id IS NOT NULL AND (submission='TERMINAL' OR cancellation='ACKNOWLEDGED')""")
            conn.execute("""CREATE INDEX sync_job ON SyncOrders(scope,job_id)
                WHERE job_id IS NOT NULL""")
        if version < 12:
            # Keep the immutable sequence/application identity separate from
            # the time a *particular* generation first became eligible.
            fields = {row[1] for row in conn.execute("PRAGMA table_info(SyncEffects)")}
            if "queued_at" not in fields:
                conn.execute("ALTER TABLE SyncEffects ADD COLUMN queued_at REAL NOT NULL DEFAULT 0")
                conn.execute("ALTER TABLE SyncEffects ADD COLUMN audit INTEGER NOT NULL DEFAULT 0")
            conn.execute("""CREATE INDEX IF NOT EXISTS sync_effect_turn
                ON SyncEffects(scope,audit,MAX(queued_at,retry_at)) WHERE state='PENDING'""")
        if version < 13:
            from api import address_cases, farmax_reviews
            if version >= 9:
                address_cases.migrate(conn)
            farmax_reviews.migrate(conn)
        if version != SCHEMA_VERSION:
            conn.execute("PRAGMA user_version={}".format(SCHEMA_VERSION))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
