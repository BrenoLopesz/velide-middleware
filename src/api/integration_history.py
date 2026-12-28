"""Adapter for server HistoryExecutionRead JSON projections (see deployment doc)."""
from services.integration_recovery import MappingUnavailable, RecoveryBlocked, sequence


ADMINISTRATIVE_ACTIONS = {
    "DELIVERY_RECONCILED", "DELIVERY_REOPENED", "DELIVERY_OUTCOME_REVISED",
}
CONVENTIONAL_EFFECTS = {
    "ROUTE_STARTED": "START_ROUTE", "ROUTE_COMPLETED": "COMPLETE_DELIVERY",
}
# HistoryExecutionRead currently exposes messages instead of typed error codes.
# Never treat a generic history error or GraphQL failure as delivery-specific.
STOP_REFUSALS = (
    "Stop requeue evidence unavailable",
    "Completed delivery conflicts with stop evidence; operator reconciliation required",
)
DELIVERY_REFUSALS = {
    "historyDeliveryStates": STOP_REFUSALS + ("Authoritative conventional execution unavailable",),
    "historyEntityEvents": STOP_REFUSALS + (
        "Conventional execution coverage unavailable before archive installation",
        "Conventional execution source unavailable",
    ),
}


class IntegrationHistory:
    batch_size = 10

    def __init__(self, client, merchant_id, baselines=None, ready=None):
        self.client, self.merchant_id = client, merchant_id
        self._states = {}
        self._installation = None
        self.baselines = baselines or {}
        self.ready = ready

    async def _query_fields(self, query, variables, fields, operation):
        if self.client._client is None or (self.ready and not self.ready()):
            raise RecoveryBlocked("Authenticated client is not open")
        response = await self.client._client.post(
            self.client._api_config.velide_server,
            json={"query": query, "variables": variables},
        )
        if self.ready and not self.ready():
            raise RecoveryBlocked("History session changed")
        response.raise_for_status()
        payload = response.json()
        data = payload.get("data")
        if payload.get("errors") or not isinstance(data, dict) or set(data) != set(fields):
            raise RecoveryBlocked("Incomplete integration history response")
        projections = {}
        for field, result in data.items():
            if (isinstance(result, dict) and result.get("success") is False
                    and result.get("data") is None
                    and result.get("error") in DELIVERY_REFUSALS.get(operation, ())):
                projections[field] = MappingUnavailable(result["error"])
                continue
            if not isinstance(result, dict) or result.get("success") is not True:
                raise RecoveryBlocked("Integration history unavailable")
            if not isinstance(result.get("data"), dict):
                raise RecoveryBlocked("Missing integration projection")
            projections[field] = result["data"]
        return projections

    async def query(self, query, variables, field):
        result = (await self._query_fields(query, variables, [field], field))[field]
        if isinstance(result, MappingUnavailable):
            raise result
        return result

    def normalize(self, data):
        if data.get("executionCoverageComplete") is not True:
            raise RecoveryBlocked("Server did not certify execution coverage")
        events = []
        for entry in data["entries"]:
            if entry.get("installationId") != data["installationId"]:
                raise RecoveryBlocked("Event belongs to a different archive installation")
            if entry.get("archiveSequence") is None:
                raise RecoveryBlocked("Unordered seed event is not an integration event")
            administrative = entry["action"] in ADMINISTRATIVE_ACTIONS
            effect_type = CONVENTIONAL_EFFECTS.get(entry["action"])
            facts = entry.get("conventional") or {}
            effects = []
            if effect_type:
                # The server must supply facts from the valid historical execution,
                # not current route membership or an administrative timestamp.
                if not all(facts.get(key) for key in ("executionId", "occurredAt")):
                    raise RecoveryBlocked("Server omitted recorded conventional execution facts")
                if effect_type == "START_ROUTE" and not facts.get("courierId"):
                    raise RecoveryBlocked("Server omitted recorded dispatch courier")
                effects = [dict(type=effect_type, occurredAt=facts["occurredAt"],
                                courierId=facts.get("courierId"))]
                if effect_type == "COMPLETE_DELIVERY" and facts.get("startedAt"):
                    effects[0]["startedAt"] = facts["startedAt"]
            events.append(dict(
                eventId=entry["eventId"], deliveryId=entry["deliveryId"],
                sourceKind=entry["kind"],
                publication=entry["publication"], archiveSequence=entry["archiveSequence"],
                origin="ADMINISTRATIVE" if administrative else "CONVENTIONAL",
                action=entry["action"], before=entry["payload"].get("before"),
                after=entry["payload"].get("after"), routeId=entry.get("routeId"),
                executionId=facts.get("executionId"),
                effectOrder=int(entry["publication"]), effects=effects,
            ))
        return dict(
            archiveInstallationId=data["installationId"],
            snapshotSequence=data["snapshotSequence"],
            # The server checks index coverage at H before returning success.
            coverageComplete=True, exhausted=data["exhausted"],
            nextCursor=data["nextCursor"], items=events,
        )

    async def reconciliation_changes(self, cursor, frontier, limit):
        data = await self.query("""
            query IntegrationChanges($merchantId: ID!, $afterCursor: String,
                $snapshotSequence: String, $limit: Int!) {
                reconciliationChanges(merchantId: $merchantId, afterCursor: $afterCursor,
                    snapshotSequence: $snapshotSequence, limit: $limit) {
                    success error data
                }
            }
        """, dict(merchantId=self.merchant_id, afterCursor=cursor,
                  snapshotSequence=frontier, limit=limit), "reconciliationChanges")
        page = self.normalize(data)
        self._installation = page["archiveInstallationId"]
        return page

    async def _load_states(self, delivery_ids, frontier):
        # One reviewed baseline applies to the whole state field. Never use
        # another delivery's proof, even within a single merchant and H.
        groups = {}
        for delivery_id in delivery_ids:
            baseline = self.baselines.get(delivery_id)
            if (delivery_id, frontier, baseline) not in self._states:
                groups.setdefault(baseline, []).append(delivery_id)
        unavailable = {}
        for baseline, ids in groups.items():
            try:
                states = await self.query("""
                    query IntegrationStates($merchantId: ID!, $deliveryIds: [ID!]!,
                        $snapshotSequence: String!, $baselineSnapshotSequence: String) {
                        historyDeliveryStates(merchantId: $merchantId,
                            deliveryIds: $deliveryIds, snapshotSequence: $snapshotSequence,
                            baselineSnapshotSequence: $baselineSnapshotSequence) {
                            success error data
                        }
                    }
                """, dict(merchantId=self.merchant_id, deliveryIds=ids,
                          snapshotSequence=frontier, baselineSnapshotSequence=baseline),
                          "historyDeliveryStates")
            except MappingUnavailable as error:
                # This field fails as a unit. Re-read only the rejected group
                # individually at the same H and with the same reviewed baseline.
                if len(ids) == 1:
                    unavailable[ids[0]] = error
                else:
                    for delivery_id in ids:
                        unavailable.update(await self._load_states([delivery_id], frontier))
                continue
            if states["snapshotSequence"] != frontier:
                raise RecoveryBlocked("Authoritative state crossed H")
            if self._installation is not None and states["installationId"] != self._installation:
                raise RecoveryBlocked("Authoritative state crossed archive installations")
            deliveries = states["deliveries"]
            missing = states.get("unavailableDeliveryIds", [])
            if (not isinstance(deliveries, list) or not isinstance(missing, list)
                    or len(deliveries) + len(missing) != len(ids)
                    or ({state["deliveryId"] for state in deliveries} | set(missing)) != set(ids)):
                raise RecoveryBlocked("Missing or duplicate authoritative delivery identity")
            for key in missing:
                unavailable[key] = MappingUnavailable("Authoritative delivery unavailable")
            for state in deliveries:
                if (state.get("archiveSequence") != frontier
                        or state.get("installationId") != states["installationId"]):
                    raise RecoveryBlocked("Authoritative identity has incomparable frontier")
                if state.get("executionCoverageComplete") is False and state["status"] is None:
                    unavailable[state["deliveryId"]] = MappingUnavailable("Authoritative delivery unavailable")
                    continue
                if state.get("executionCoverageComplete") is not True:
                    raise RecoveryBlocked("Authoritative execution coverage unavailable")
                if state.get("executionCoveredByBaseline"):
                    if (baseline is None or state.get("baselineSnapshotSequence") != baseline
                            or sequence(state.get("lastChangedSequence")) > sequence(baseline)
                            or sequence(baseline) > sequence(frontier)):
                        raise RecoveryBlocked("Authoritative baseline exceeds reviewed coverage")
                self._states[state["deliveryId"], frontier, baseline] = (states["installationId"], state)
        return unavailable

    async def history_batch(self, cursors, frontier, limit):
        """Use bounded GraphQL aliases; each execution stream keeps its own cursor."""
        if not 1 <= len(cursors) <= self.batch_size:
            raise ValueError("Invalid execution batch size")
        pages = await self._load_states(cursors, frontier)
        cursors = {key: cursor for key, cursor in cursors.items() if key not in pages}
        if not cursors:
            return pages
        variables = dict(merchantId=self.merchant_id, snapshotSequence=frontier, limit=limit)
        declarations = ["$merchantId: ID!", "$snapshotSequence: String!", "$limit: Int!"]
        fields, aliases = [], {}
        for index, (delivery_id, cursor) in enumerate(cursors.items()):
            # Only generated integer suffixes enter the document. All values,
            # including opaque cursors, remain GraphQL variables.
            suffix = str(index) if len(cursors) > 1 else ""
            alias = "events" + suffix if suffix else "historyEntityEvents"
            aliases[alias] = delivery_id
            declarations.extend([f"$deliveryId{suffix}: ID!", f"$afterCursor{suffix}: String",
                                 f"$baselineSnapshotSequence{suffix}: String"])
            variables["deliveryId" + suffix] = delivery_id
            variables["afterCursor" + suffix] = cursor
            variables["baselineSnapshotSequence" + suffix] = (
                self.baselines.get(delivery_id) if cursor is None else None)
            fields.append(f"""{alias}: historyEntityEvents(merchantId: $merchantId, projection: INTEGRATION,
                deliveryId: $deliveryId{suffix}, afterCursor: $afterCursor{suffix},
                snapshotSequence: $snapshotSequence, limit: $limit,
                baselineSnapshotSequence: $baselineSnapshotSequence{suffix}) {{ success error data }}""")
        query = "query IntegrationExecution(" + ",".join(declarations) + ") {" + "\n".join(fields) + "}"
        data = await self._query_fields(query, variables, aliases, "historyEntityEvents")
        for alias, delivery_id in aliases.items():
            key = delivery_id, frontier, self.baselines.get(delivery_id)
            if isinstance(data[alias], MappingUnavailable):
                pages[delivery_id] = data[alias]
                del self._states[key]
                continue
            installation, state = self._states[key]
            if data[alias]["installationId"] != installation:
                raise RecoveryBlocked("State and events have different archive installations")
            page = self.normalize(data[alias])
            if any(event["deliveryId"] != delivery_id for event in page["items"]):
                raise RecoveryBlocked("History returned a different delivery")
            pages[delivery_id] = dict(page, state=state)
            if page["exhausted"]:
                del self._states[key]
        return pages

    async def history_entity_events(self, delivery_id, cursor, frontier, limit):
        pages = await self.history_batch({delivery_id: cursor}, frontier, limit)
        if isinstance(pages[delivery_id], MappingUnavailable):
            raise pages[delivery_id]
        return pages[delivery_id]
