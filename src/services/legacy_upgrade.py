"""Evidence-driven upgrade of existing identities, checkpoints and obligations.

The manifest is an explicit migration input, never inferred from terminal status.
All network validation finishes before one SQLite transaction installs the upgrade.
"""
import json

from services.integration_recovery import (
    JointRecovery, RecoveryBlocked, canonical, digest, internal_identity,
    recorded_time, sequence,
)


def review(value):
    if not isinstance(value, dict):
        raise RecoveryBlocked("Missing reviewed legacy coverage evidence")
    if not all(isinstance(value.get(k), str) and value[k].strip()
               for k in ("reviewer", "reviewedAt", "reference", "sha256")):
        raise RecoveryBlocked("Legacy evidence requires reviewer, time, reference and digest")
    recorded_time(value["reviewedAt"])
    if len(value["sha256"]) != 64 or any(c not in "0123456789abcdef" for c in value["sha256"]):
        raise RecoveryBlocked("Invalid evidence SHA-256")


def inventory_db(db):
    mappings = db.execute(
            "SELECT external_delivery_id,internal_delivery_id FROM DeliveryMapping "
            "ORDER BY external_delivery_id"
        ).fetchall()
    imports = db.execute(
            "SELECT internal_id,variables,response FROM IntegrationImportIntent ORDER BY internal_id"
        ).fetchall()
    if len({internal_identity(row[0]) for row in imports}) != len(imports):
        raise RecoveryBlocked("Ambiguous legacy import identity")
    # Protect every existing recovery receipt/checkpoint against concurrent changes.
    recovery = {name: db.execute("SELECT * FROM " + name + " ORDER BY 1").fetchall()
                for name in ("IntegrationScope", "IntegrationProjection", "IntegrationExecution",
                             "IntegrationEffect", "IntegrationImportJob", "IntegrationBaseline", "IntegrationSuperseded",
                             "IntegrationEffectWait", "IntegrationLegacyEffectEvidence", "IntegrationLegacyImportOriginal",
                             "IntegrationHistoryHold")}
    return dict(mappings=[list(row) for row in mappings],
                imports=[[row[0], digest(json.loads(row[1]))] for row in imports
                         if json.loads(row[1]).get("protocol") not in ("import-delivery-v1", "legacy-linked")],
                recoveryHash=digest([recovery, imports]))


def inventory(store):
    with store.transaction() as db:
        return inventory_db(db)


def plan(store, migration_id):
    current = inventory(store)
    return dict(
        schemaVersion=1, migrationId=migration_id, scope=store.scope,
        inventoryHash=digest(current), installationId=None,
        restoredMappings=[],
        mappings=[
            dict(deliveryId=delivery, internalId=internal, baselineSequence=None,
                 coverage=None, evidence=None, legacyEvents=[])
            for delivery, internal in current["mappings"]
        ],
        imports=[
            dict(internalId=internal, originalCommandHash=command_hash,
                 resolution="UNRESOLVED", evidence=None)
            for internal, command_hash in current["imports"]
        ],
    )


class LegacyUpgrade:
    def __init__(self, store, source, import_api=None):
        self.store, self.source, self.import_api = store, source, import_api

    async def apply(self, manifest):
        if manifest.get("schemaVersion") != 1 or manifest.get("scope") != self.store.scope:
            raise RecoveryBlocked("Legacy manifest schema/scope mismatch")
        migration_id = manifest.get("migrationId")
        if not isinstance(migration_id, str) or not migration_id.strip():
            raise RecoveryBlocked("Migration requires a stable identity")
        manifest_hash = digest(manifest)
        with self.store.transaction() as db:
            previous = db.execute(
                "SELECT manifest_hash FROM IntegrationUpgrade WHERE migration_id=?",
                (migration_id,),
            ).fetchone()
        if previous:
            if previous[0] != manifest_hash:
                raise RecoveryBlocked("Migration identity was reused with different input")
            return False
        original_inventory = inventory(self.store)
        if manifest.get("inventoryHash") != digest(original_inventory):
            raise RecoveryBlocked("Migration inventory changed")

        first = await self.source.reconciliation_changes(None, None, 200)
        installation, frontier = first["archiveInstallationId"], first["snapshotSequence"]
        if manifest.get("installationId") != installation:
            raise RecoveryBlocked("Migration must identify the verified archive installation")
        engine = JointRecovery(self.store, self.source)
        engine.validate_page(first, installation, frontier)
        rows = manifest.get("mappings", [])
        identities = [(row.get("deliveryId"), internal_identity(row.get("internalId")))
                      for row in rows]
        if len(set(identities)) != len(identities) or set(identities) != {
            (row[0], internal_identity(row[1])) for row in original_inventory["mappings"]
        }:
            raise RecoveryBlocked("Manifest must cover every active and archived mapping")
        rows = rows + manifest.get("restoredMappings", [])
        if (len({row["deliveryId"] for row in rows}) != len(rows)
                or len({internal_identity(row["internalId"]) for row in rows}) != len(rows)):
            raise RecoveryBlocked("Restored mappings conflict with stable identities")

        # Persist the hold before requesting pinned evidence. Even a crash or
        # stop-evidence refusal must fence the prior outbox on offline restart.
        with self.store.transaction() as db:
            if digest(inventory_db(db)) != manifest["inventoryHash"]:
                raise RecoveryBlocked("Migration inventory changed during validation")
            self.store.hold_outstanding_history(db)
            held_hash = digest(inventory_db(db))
        prepared = []
        for row in rows:
            review(row.get("evidence"))
            correction_review = row.get("correctionReview")
            if correction_review is not None:
                if (not isinstance(correction_review, dict)
                        or correction_review.get("disposition") not in ("PRESERVE", "APPLY")):
                    raise RecoveryBlocked("Invalid correction review disposition")
                sequence(correction_review.get("sequence"))
                review(correction_review.get("evidence"))
            baseline = row.get("baselineSequence")
            coverage = row.get("coverage")
            if coverage not in ("NO_PRIOR_EFFECTS", "COMPLETE_THROUGH_BASELINE"):
                raise RecoveryBlocked("Unproven legacy execution coverage")
            if coverage == "NO_PRIOR_EFFECTS" and baseline is not None:
                raise RecoveryBlocked("No-effects proof cannot skip conventional history")
            if coverage == "COMPLETE_THROUGH_BASELINE":
                if baseline is None or sequence(baseline) > sequence(frontier):
                    raise RecoveryBlocked("Invalid reviewed legacy baseline")
                self.source.baselines[row["deliveryId"]] = baseline
            else:
                self.source.baselines.pop(row["deliveryId"], None)
            delivery_id = row["deliveryId"]
            with self.store.transaction() as db:
                checkpoint = db.execute("SELECT cursor FROM IntegrationExecution WHERE delivery_id=?",
                                        (delivery_id,)).fetchone()
                old_baseline = db.execute("SELECT installation,frontier FROM IntegrationBaseline WHERE delivery_id=?",
                                         (delivery_id,)).fetchone()
            if old_baseline and old_baseline != (installation, baseline):
                raise RecoveryBlocked("Reviewed baseline conflicts with installed coverage")

            async def fetch(cursor, cut):
                return await self.source.history_entity_events(delivery_id, cursor, cut, 200)

            events, cursor, state = await engine.pages(
                fetch, checkpoint[0] if checkpoint else None, installation, frontier
            )
            if not state or state.get("deliveryId") != delivery_id:
                raise RecoveryBlocked("Legacy mapping has no authoritative identity")
            if any(event["deliveryId"] != delivery_id for event in events):
                raise RecoveryBlocked("History returned another legacy identity")
            legacy = row.get("legacyEvents", [])
            if coverage == "NO_PRIOR_EFFECTS" and legacy:
                raise RecoveryBlocked("No-effects proof conflicts with legacy obligations")
            for item in legacy:
                event = item["event"]
                if event["deliveryId"] != delivery_id:
                    raise RecoveryBlocked("Legacy event belongs to another delivery")
                if sequence(event["archiveSequence"]) > sequence(baseline) and (
                        not old_baseline or sequence(event["archiveSequence"]) > sequence(frontier)
                        or item.get("disposition") not in ("CONFIRMED", "PENDING")):
                    raise RecoveryBlocked("Legacy obligation exceeds reviewed baseline")
                if item.get("disposition") not in ("PENDING", "CONFIRMED", "UNCERTAIN"):
                    raise RecoveryBlocked("Every old effect needs a definite recovery disposition")
                review(item.get("evidence"))
                # UNCERTAIN is retained inflight; connector receipt verification owns retry.
                if not event.get("effects"):
                    raise RecoveryBlocked("Legacy obligation lacks canonical recorded facts")
            prepared.append((row, events, cursor, state))

        imports = await self._prepare_imports(
            manifest.get("imports", []), original_inventory,
            {internal_identity(row["internalId"]): row["deliveryId"] for row in rows},
        )
        with self.store.transaction() as db:
            # Recheck identities atomically; a new order invalidates the reviewed plan.
            current = inventory_db(db)
            if digest(current) != held_hash:
                raise RecoveryBlocked("Migration inventory changed during validation")
            self.store.bind_installation(db, installation)
            for row in manifest.get("restoredMappings", []):
                db.execute("INSERT INTO DeliveryMapping(external_delivery_id,internal_delivery_id,status) "
                           "VALUES(?,?,'ADICIONADO')",
                           (row["deliveryId"], internal_identity(row["internalId"])))
            for row, events, cursor, state in prepared:
                internal_id = dict(original_inventory["mappings"]).get(
                    row["deliveryId"], internal_identity(row["internalId"])
                )
                for item in row.get("legacyEvents", []):
                    event = item["event"]
                    # Above the installed baseline this manifest may only
                    # resolve an existing uncertain write, never invent one.
                    resolving = sequence(event["archiveSequence"]) > sequence(row["baselineSequence"])
                    if resolving and not db.execute(
                            "SELECT 1 FROM IntegrationEvent WHERE installation=? AND source_kind=? "
                            "AND event_id=? AND delivery_id=?",
                            (installation, event["sourceKind"], event["eventId"], row["deliveryId"])).fetchone():
                        raise RecoveryBlocked("Missing post-baseline event identity")
                    self.store.save_event(db, installation, event)
                    for effect in event["effects"]:
                        key = self.store.save_effect(db, installation, internal_id, event, effect,
                                                     resolve_existing=resolving)
                        disposition = item["disposition"]
                        if disposition in ("PENDING", "CONFIRMED"):
                            db.execute("DELETE FROM IntegrationEffectWait WHERE effect_key=? "
                                       "AND kind='VERIFY_RECEIPT'", (key,))
                        db.execute(
                            "INSERT INTO IntegrationLegacyEffectEvidence VALUES(?,?,?) "
                            "ON CONFLICT(effect_key) DO UPDATE SET "
                            "disposition=excluded.disposition,evidence=excluded.evidence",
                            (key, disposition, canonical(item["evidence"])),
                        )
                        if disposition == "CONFIRMED":
                            db.execute("UPDATE IntegrationEffect SET state='confirmed' WHERE effect_key=?",
                                       (key,))
                        elif disposition == "UNCERTAIN":
                            db.execute("UPDATE IntegrationEffect SET state='inflight' "
                                       "WHERE effect_key=? AND state<>'confirmed'", (key,))
                        else:
                            # Reviewed PENDING is proof this old attempt was not
                            # applied. It can clear uncertainty, never a confirmation.
                            db.execute("UPDATE IntegrationEffect SET state='pending' "
                                       "WHERE effect_key=? AND state<>'confirmed'", (key,))
                for event in events:
                    self.store.save_event(db, installation, event)
                    for effect in event["effects"]:
                        self.store.save_effect(db, installation, internal_id, event, effect)
                self.store.correct_execution(db, installation, frontier, state, internal_id,
                                             row.get("baselineSequence"), row.get("correctionReview"), events)
                self.store.apply_projection(db, installation, frontier, state)
                db.execute("DELETE FROM IntegrationHistoryHold WHERE delivery_id=?", (row["deliveryId"],))
                # This end cursor covers the exact persisted obligations fetched from
                # the existing checkpoint, or from the explicitly reviewed baseline.
                existing = db.execute(
                    "SELECT cursor FROM IntegrationExecution WHERE delivery_id=?",
                    (row["deliveryId"],),
                ).fetchone()
                if not existing:
                    db.execute("INSERT INTO IntegrationExecution VALUES(?,?,?)",
                               (row["deliveryId"], cursor, canonical(row["evidence"])))
                else:
                    db.execute("UPDATE IntegrationExecution SET cursor=? WHERE delivery_id=?",
                               (cursor, row["deliveryId"]))
                if row.get("baselineSequence") is not None:
                    db.execute(
                        "INSERT OR IGNORE INTO IntegrationBaseline VALUES(?,?,?,?)",
                        (row["deliveryId"], installation, row["baselineSequence"],
                         canonical(row["evidence"])),
                    )
            for internal_id, frozen, job_id, status, error, response in imports:
                db.execute(
                    "INSERT INTO IntegrationLegacyImportOriginal "
                    "SELECT internal_id,?,variables,response FROM IntegrationImportIntent WHERE internal_id=?",
                    (migration_id, internal_id),
                )
                db.execute(
                    "UPDATE IntegrationImportIntent SET variables=?,response=? WHERE internal_id=?",
                    (canonical(frozen), canonical(response) if response else None, internal_id),
                )
                if job_id or not response:
                    db.execute(
                        "INSERT INTO IntegrationImportJob VALUES(?,?,?,?) "
                        "ON CONFLICT(internal_id) DO UPDATE SET job_id=excluded.job_id,"
                        "status=excluded.status,error=excluded.error",
                        (internal_id, job_id, status, error),
                    )
            # Validate the combined ledger, including confirmations already installed
            # by previous runs. An earlier pending write is not safe merely because
            # newer effects have been removed from the dispatch queue as confirmed.
            # UNCERTAIN obligations remain admissible: dispatch only verifies them.
            if self.store.unsafe_effect_writes(db):
                raise RecoveryBlocked(
                    "Unsafe ERP effect order: pending writes precede confirmed or uncertain "
                    "effects, or have ambiguous ordering; reviewed legacy evidence required"
                )
            db.execute("INSERT INTO IntegrationUpgrade VALUES(?,?,?)",
                       (migration_id, manifest_hash, canonical(manifest)))
        return True

    async def _prepare_imports(self, resolutions, current, mappings):
        expected = {internal_identity(key): (key, command_hash)
                    for key, command_hash in current["imports"]}
        if len(resolutions) != len(expected):
            raise RecoveryBlocked("Manifest must resolve every legacy import and receipt")
        result, seen = [], set()
        for item in resolutions:
            internal_id = internal_identity(item.get("internalId"))
            if (internal_id not in expected or internal_id in seen
                    or item.get("originalCommandHash") != expected[internal_id][1]):
                raise RecoveryBlocked("Legacy import identity/command mismatch")
            seen.add(internal_id)
            stored_id = expected[internal_id][0]
            review(item.get("evidence"))
            resolution = item.get("resolution")
            with self.store.transaction() as db:
                previous = db.execute("SELECT response FROM IntegrationImportIntent WHERE internal_id=?",
                                      (stored_id,)).fetchone()
            previous_receipt = json.loads(previous[0]) if previous and previous[0] else None
            if previous_receipt and resolution != "LINK_EXISTING":
                raise RecoveryBlocked("Completed legacy receipt must retain its delivery identity")
            if resolution == "LINK_EXISTING":
                receipt = item.get("response") or {}
                if (not receipt.get("id") or internal_id not in mappings
                        or receipt["id"] != mappings[internal_id]
                        or previous_receipt and previous_receipt.get("id") != receipt["id"]):
                    raise RecoveryBlocked("Linked import must have a reviewed existing mapping")
                recorded_time(receipt.get("createdAt"))
                # No mutation is sent; cached acknowledgement reuses this exact identity.
                result.append((stored_id, {"protocol": "legacy-linked"}, None, "COMPLETED", None, receipt))
                continue
            if resolution not in ("RESUME_JOB", "KNOWN_NOT_ACCEPTED"):
                raise RecoveryBlocked("Unresolved legacy import cannot be resubmitted")
            request = item.get("input") or {}
            if request.get("merchantId") != self.store.scope[0] or not request.get("idempotencyKey"):
                raise RecoveryBlocked("Legacy import requires exact merchant/key")
            recorded_time(request.get("createdAtIntent"))
            job_id = item.get("jobId")
            status, error, response = "UNSENT", None, None
            if resolution == "RESUME_JOB":
                if not self.import_api or not job_id:
                    raise RecoveryBlocked("Job resume requires server verification")
                from api.import_delivery import JOB_QUERY
                payload = await self.import_api.query(JOB_QUERY, {"jobId": job_id}, "getJobStatus")
                job = payload.get("job") or {}
                if (job.get("id") != job_id or job.get("merchantId") != self.store.scope[0]
                        or job.get("status") not in ("PENDING", "PROCESSING", "FAILED", "COMPLETED")
                        or (job.get("payload") or {}).get("idempotencyKey") != request["idempotencyKey"]
                        or recorded_time((job.get("payload") or {}).get("createdAtIntent"))
                        != recorded_time(request["createdAtIntent"])):
                    raise RecoveryBlocked("Legacy job does not match verified import")
                status = job["status"]
                if status == "FAILED":
                    failure = job.get("result") or {}
                    error = failure.get("errorCode") or failure.get("error") or "Import failed"
                if status == "COMPLETED":
                    delivery_id = (job.get("result") or {}).get("deliveryId")
                    if not delivery_id or mappings.get(internal_id) != delivery_id:
                        raise RecoveryBlocked("Completed legacy job requires reviewed mapping coverage")
                    recorded_time(job.get("createdAt"))
                    response = dict(id=delivery_id, createdAt=job["createdAt"])
                elif internal_id in mappings:
                    raise RecoveryBlocked("Unfinished import conflicts with stable mapping")
            elif job_id:
                raise RecoveryBlocked("Nonacceptance proof cannot carry an accepted job")
            elif internal_id in mappings:
                raise RecoveryBlocked("Nonacceptance proof conflicts with stable mapping")
            result.append((stored_id, dict(protocol="import-delivery-v1", input=request),
                           job_id, status, error, response))
        return result
