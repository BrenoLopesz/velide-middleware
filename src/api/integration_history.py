"""Adapter for server HistoryExecutionRead JSON projections (see deployment doc)."""
from services.integration_recovery import RecoveryBlocked, sequence


ADMINISTRATIVE_ACTIONS = {
    "DELIVERY_RECONCILED", "DELIVERY_REOPENED", "DELIVERY_OUTCOME_REVISED",
}
CONVENTIONAL_EFFECTS = {
    "ROUTE_STARTED": "START_ROUTE", "ROUTE_COMPLETED": "COMPLETE_DELIVERY",
}


class IntegrationHistory:
    def __init__(self, client, merchant_id, baselines=None):
        self.client, self.merchant_id = client, merchant_id
        self._states = {}
        self.baselines = baselines or {}

    async def query(self, query, variables, field):
        if self.client._client is None:
            raise RecoveryBlocked("Authenticated client is not open")
        response = await self.client._client.post(
            self.client._api_config.velide_server,
            json={"query": query, "variables": variables},
        )
        response.raise_for_status()
        payload = response.json()
        result = payload.get("data", {}).get(field)
        if payload.get("errors") or not result or result.get("success") is not True:
            raise RecoveryBlocked("Integration history unavailable: " + str(result))
        if not isinstance(result.get("data"), dict):
            raise RecoveryBlocked("Missing integration projection")
        return result["data"]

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
        return self.normalize(data)

    async def history_entity_events(self, delivery_id, cursor, frontier, limit):
        baseline = self.baselines.get(delivery_id)
        cache_key = (delivery_id, frontier, baseline)
        if cache_key not in self._states:
            states = await self.query("""
                query IntegrationStates($merchantId: ID!, $deliveryIds: [ID!]!,
                    $snapshotSequence: String!, $baselineSnapshotSequence: String) {
                    historyDeliveryStates(merchantId: $merchantId,
                        deliveryIds: $deliveryIds, snapshotSequence: $snapshotSequence,
                        baselineSnapshotSequence: $baselineSnapshotSequence) {
                        success error data
                    }
                }
            """, dict(merchantId=self.merchant_id, deliveryIds=[delivery_id],
                      snapshotSequence=frontier, baselineSnapshotSequence=baseline),
                      "historyDeliveryStates")
            if states["snapshotSequence"] != frontier:
                raise RecoveryBlocked("Authoritative state crossed H")
            matches = [state for state in states["deliveries"]
                       if state["deliveryId"] == delivery_id]
            if len(matches) != 1:
                raise RecoveryBlocked("Missing authoritative delivery identity")
            if matches[0].get("executionCoverageComplete") is not True:
                raise RecoveryBlocked("Authoritative execution coverage unavailable")
            if (matches[0].get("archiveSequence") != frontier
                    or matches[0].get("installationId") != states["installationId"]):
                raise RecoveryBlocked("Authoritative identity has incomparable frontier")
            state = matches[0]
            if state.get("executionCoveredByBaseline"):
                if (baseline is None or state.get("baselineSnapshotSequence") != baseline
                        or sequence(state.get("lastChangedSequence")) > sequence(baseline)
                        or sequence(baseline) > sequence(frontier)):
                    raise RecoveryBlocked("Authoritative baseline exceeds reviewed coverage")
            self._states[cache_key] = (states["installationId"], matches[0])
        data = await self.query("""
            query IntegrationExecution($merchantId: ID!, $deliveryId: ID!,
                $afterCursor: String, $snapshotSequence: String!, $limit: Int!,
                $baselineSnapshotSequence: String) {
                historyEntityEvents(merchantId: $merchantId, projection: INTEGRATION,
                    deliveryId: $deliveryId, afterCursor: $afterCursor,
                    snapshotSequence: $snapshotSequence, limit: $limit,
                    baselineSnapshotSequence: $baselineSnapshotSequence) {
                    success error data
                }
            }
        """, dict(merchantId=self.merchant_id, deliveryId=delivery_id, afterCursor=cursor,
                  snapshotSequence=frontier, limit=limit,
                  baselineSnapshotSequence=baseline if cursor is None else None),
                  "historyEntityEvents")
        installation, state = self._states[cache_key]
        if data["installationId"] != installation:
            raise RecoveryBlocked("State and events have different archive installations")
        result = self.normalize(data)
        result["state"] = state
        return result
