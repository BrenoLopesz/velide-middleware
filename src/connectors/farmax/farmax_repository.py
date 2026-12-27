"""Velide-led delivery projection and complete Farmax cancellation snapshots.

Delivery writes are atomic and deliberately exclude cashier transfer/settlement.
Matching fields acknowledges this projection, not the entire native ERP workflow.
"""
import logging
from time import monotonic, perf_counter
import uuid
from collections import defaultdict
from contextlib import nullcontext
from datetime import date, datetime, time
from itertools import chain
from typing import List, Tuple

import pytz
from pydantic import ValidationError
from sqlalchemy import inspect, text

from connectors.farmax.intake_window import intake_timestamp
from connectors.farmax import related_records
from connectors.farmax.destination import destination_change
from connectors.farmax.identity import normalize_farmax_id
from connectors.farmax.errors import (FarmaxDeliveryMissing, FarmaxEvidenceError, FarmaxWaitingError,
                                      FarmaxItemsPending, FarmaxItemDetailsPending, FarmaxClocksPending,
                                      FarmaxMappingMissing, FarmaxCheckoutPending, FarmaxReturnRecorded)
from connectors.farmax.projection_ledger import KEYS, WHERE, ProjectionLedger
from connectors.farmax.sale_status import ACTIVE, PRESALE_TYPES, item_status
from models.farmax_models import DeliveryLog, FarmaxDelivery, FarmaxDeliveryman, FarmaxSale
from services.integration_recovery import RecoveryBlocked, RecoveryDeferred, digest, recorded_time
from utils.sync_timing import timing


def _record(row):
    return {key.lower(): value for key, value in row._mapping.items()}


def _day(value):
    if isinstance(value, datetime):
        return value.date()
    return value if isinstance(value, date) else date.fromisoformat(value)


def _clock(value):
    return value if isinstance(value, time) else time.fromisoformat(value)


def _item_key(row):
    return tuple(row[key] for key in KEYS)


class FarmaxRepository:
    LOG_TABLE_NAME = "DELIVERYLOG"
    DELIVERY_FIELDS = "CD_VENDA,CD_FILIAL,CD_CLIENTE,NOME,BAIRRO,DATA,STATUS,CD_ENTREGADOR,HORA_SAIDA,HORA_CHEGADA"
    SALE_FIELDS = "CD_VENDA,CD_FILIAL,CD_CLIENTE,ID_PRODUTO,ORDEM,CD_PRODUTO,DATA_CAIXA,HORA,TEMPENDERECO,TEMPREFERENCIA,STATUS,CONCLUIDO,ENTREGA,TIPO_VENDA,TROCA,PRECO_TOTAL"

    def __init__(self, engine, journal=None, log_available=True, *, capture_verified=True):
        self.logger = logging.getLogger(__name__)
        self._engine, self._journal = engine, journal
        self.log_available = log_available
        self.capture_verified = capture_verified
        self._expected_branch = None

    def apply_integration_effect(self, effect, driver_id=None, *, source_check=None):
        """Atomic ERP receipt + writes; retry verifies an uncertain prior commit.

        VELIDE_EFFECT_RECEIPTS must be installed by the deployment migration.
        Do not infer receipt existence from the sale's current status.
        """
        correction = effect.get("origin") == "CORRECTION" and effect.get("sourceKind") == "CORRECTION"
        if effect.get("origin") != "CONVENTIONAL" and not correction:
            raise RecoveryBlocked("Administrative outcomes cannot update Farmax")
        reset = correction and effect.get("type") == "RESET_DELIVERY"
        if not reset and effect.get("type") not in ("START_ROUTE", "COMPLETE_DELIVERY"):
            raise RecoveryBlocked("Unsupported Farmax effect")
        required = ("effectKey", "sourceEventId", "deliveryId")
        if not reset:
            required += ("routeId", "executionId")
        if not all(effect.get(key) for key in required):
            raise RecoveryBlocked("Missing canonical execution identity")
        occurred = None if reset else recorded_time(effect.get("occurredAt"))
        # New scoped effects use the same item provenance and compare-and-set
        # rules as native projections. Older clock-only receipts remain readable.
        reversible = bool(effect.get("installationId") and (
            reset or effect["type"] == "START_ROUTE" or effect.get("startedAt")))
        if correction and (not reversible or effect["sourceEventId"] != effect.get("archiveSequence")):
            raise RecoveryBlocked("Missing verified delivery correction")
        if reversible:
            try:
                ProjectionLedger(self._engine).ensure()
            except FarmaxEvidenceError as error:
                raise RecoveryBlocked(str(error)) from error
        payload_hash = digest(effect)
        with self._engine.begin() as conn:
            if self._verified_receipt(conn, effect, driver_id):
                return
            # A duplicate concurrent transaction fails here, before business writes.
            # Its retry observes the first transaction's committed receipt.
            conn.execute(text(
                "INSERT INTO VELIDE_EFFECT_RECEIPTS(EFFECT_KEY,PAYLOAD_HASH) "
                "VALUES(:key,:payload)"
            ), {"key": effect["effectKey"], "payload": payload_hash})
            try:
                sale = int(normalize_farmax_id(effect["internalId"]))
                snapshot = self._snapshot(conn, sale, lock=True)
                delivery, sales, context = snapshot
                active = self._ordinary_sale(sales)
                expected = source_check(context) if source_check else effect.get("source_context")
                if not expected or not expected.get("item_keys"):
                    raise RecoveryBlocked("Missing scoped VENDAS identity")
                self._check_episode(conn, sale, expected)
                self._check_source_context(sale, context, expected)
                if reversible:
                    kind = effect["type"]
                    if kind == "COMPLETE_DELIVERY" and any(item["concluido"] != "S" for item in active):
                        raise RecoveryDeferred("Aguardando a finalização da venda no caixa do Farmax.",
                                               FarmaxCheckoutPending.kind)
                    if not reset and (not effect.get("courierId") or driver_id is None):
                        raise RecoveryBlocked("Missing verified courier for recorded departure")
                    projection = dict(
                        operation={"RESET_DELIVERY": "WAITING", "START_ROUTE": "IN_ROUTE",
                                   "COMPLETE_DELIVERY": "DONE"}[kind],
                        execution_id=effect.get("executionId"), courier_local_id=driver_id,
                        started_at=effect.get("startedAt") if kind == "COMPLETE_DELIVERY" else effect.get("occurredAt"),
                        completed_at=effect.get("occurredAt") if kind == "COMPLETE_DELIVERY" else None,
                        application_id=str(uuid.uuid5(uuid.NAMESPACE_URL, effect["effectKey"])),
                        route_action=True, generation=int(effect["archiveSequence"]), source_context=expected,
                        source_scope=digest(["history", effect["installationId"], effect["deliveryId"], context["branch_id"]]),
                        farmax_episode=expected.get("farmax_episode"),
                    )
                    result = self._execute_projection(sale, projection, None, True, None, connection=conn)
                    return result["outcome"]
                elif effect["type"] == "START_ROUTE":
                    self._project(conn, sale, snapshot, "IN_ROUTE", driver_id, occurred.time(), None, True)
                else:
                    # The historical feed does not prove whether S/N is an
                    # intermediate pre-sale conversion. Require cashier evidence.
                    if any(item["concluido"] != "S" for item in active):
                        raise RecoveryDeferred("Aguardando a finalização da venda no caixa do Farmax.",
                                               FarmaxCheckoutPending.kind)
                    if effect.get("startedAt") is not None:
                        started = recorded_time(effect["startedAt"])
                        if started > occurred:
                            raise RecoveryBlocked("Completion precedes departure")
                        if not effect.get("courierId") or driver_id is None:
                            raise RecoveryBlocked("Missing verified courier for recorded departure")
                        departure = started.time()
                    else:
                        # Older obligations carry only the physical return. Do
                        # not infer a start from an administrative timestamp.
                        if delivery["hora_saida"] is None or delivery["status"] not in ("R", "V"):
                            raise RecoveryDeferred("Aguardando a saída confirmada no Farmax.", "DEPARTURE_PENDING")
                        departure = _clock(delivery["hora_saida"])
                    courier = delivery["cd_entregador"] if driver_id is None else driver_id
                    self._project(conn, sale, snapshot, "DONE", courier, departure, occurred.time(), True)
            except FarmaxWaitingError as error:
                raise RecoveryDeferred(str(error), error.kind) from error
            except (ValueError, TypeError, KeyError) as error:
                raise RecoveryBlocked("VENDAS/ENTREGAS: " + str(error)) from error

    def verify_integration_effect(self, effect, driver_id=None):
        with self._engine.connect() as conn:
            return self._verified_receipt(conn, effect, driver_id)

    def integration_projection_outcome(self, effect):
        """Recover a partial item reversal after a lost local acknowledgment."""
        if not effect.get("installationId") or effect["type"] == "COMPLETE_DELIVERY":
            return None
        with self._engine.connect() as conn:
            if not inspect(conn).has_table("VELIDE_PROJECTION_APPLY"):
                return None  # A verified pre-upgrade receipt has no projection ledger.
            application = str(uuid.uuid5(uuid.NAMESPACE_URL, effect["effectKey"]))
            receipt = ProjectionLedger(self._engine).get(conn, application)
            return receipt.get("outcome") if receipt else None

    def _verified_receipt(self, conn, effect, driver_id=None):
        receipt = conn.execute(text(
            "SELECT PAYLOAD_HASH FROM VELIDE_EFFECT_RECEIPTS WHERE EFFECT_KEY=:key"
        ), {"key": effect["effectKey"]}).fetchone()
        if not receipt:
            return None
        if receipt[0].strip() != digest(effect):
            raise RecoveryBlocked("ERP effect identity/payload mismatch: receipt differs from obligation")
        # Old completion receipts hashed the requested time even when the
        # writer kept a different manual return. A mismatch needs review;
        # the same receipt never authorizes a second write. A start receipt
        # can legitimately have been superseded by a later completion.
        if effect.get("type") == "COMPLETE_DELIVERY":
            try:
                sale = int(normalize_farmax_id(effect["internalId"]))
                delivery, sales, context = self._snapshot(conn, sale)
                if effect.get("source_context"):
                    self._check_source_context(sale, context, effect["source_context"])
                active = self._ordinary_sale(sales, completing=True)
                expected = dict(status="V", hora_chegada=self._stored_clock(recorded_time(effect["occurredAt"]).time()))
                if effect.get("startedAt") is not None:
                    expected["hora_saida"] = self._stored_clock(recorded_time(effect["startedAt"]).time())
                if driver_id is not None:
                    expected["cd_entregador"] = int(normalize_farmax_id(driver_id))
                if (delivery["hora_saida"] is None or not delivery["cd_entregador"]
                        or any(row["concluido"] != "S" for row in active)
                        or any(self._field_value(delivery, key) != value for key, value in expected.items())):
                    raise RecoveryBlocked("Retorno no Farmax diverge do recibo do Velide. Confira a entrega antes de continuar.")
            except (ValueError, TypeError, KeyError) as error:
                raise RecoveryBlocked("VENDAS/ENTREGAS: " + str(error)) from error
        return True

    def _build_in_clause_params(self, values):
        return ", ".join(":v{}".format(i) for i in range(len(values))), {"v{}".format(i): value for i, value in enumerate(values)}

    def _branch(self, conn):
        return self._checked_branch(conn.execute(text("SELECT CD_FILIAL FROM PARAMETROS")).fetchall())

    def _detail_source(self, conn):
        # Some installations lack ENDERECO. Check metadata in the same read
        # as the branch, before preparing any query that names the column.
        if self._engine.dialect.name == "sqlite":
            sql = """SELECT CD_FILIAL, f.name FROM PARAMETROS
                     LEFT JOIN (SELECT name FROM pragma_table_info('ENTREGAS')
                                WHERE upper(name)='ENDERECO' LIMIT 1) f ON 1=1"""
        else:
            sql = """SELECT CD_FILIAL, f.RDB$FIELD_NAME FROM PARAMETROS
                     LEFT JOIN RDB$RELATION_FIELDS f
                     ON f.RDB$RELATION_NAME='ENTREGAS' AND f.RDB$FIELD_NAME='ENDERECO'"""
        rows = conn.execute(text(sql)).fetchall()
        branch = self._checked_branch(rows)
        return branch, bool(rows[0][1])

    def _checked_branch(self, branches):
        if len(branches) != 1:
            raise FarmaxEvidenceError("Local branch is not a singleton")
        branch = normalize_farmax_id(branches[0][0])
        if self._expected_branch is not None and branch != self._expected_branch:
            raise FarmaxEvidenceError("Configured Farmax branch changed")
        if self._journal:
            self._journal.bind_farmax_branch(branch)
        self._expected_branch = branch
        return branch

    def _snapshot(self, conn, sale_id, lock=False, linked=False):
        # The writer must also see installation-specific columns that are not
        # part of intake. In particular, VENDAS_BIU0 can clear CHEQUE when the
        # only assigned column is STATUS. Never put these rows in a receipt.
        branch = self._branch(conn)
        suffix = " WITH LOCK" if lock and self._engine.dialect.name.startswith("firebird") else ""
        deliveries = conn.execute(text("SELECT * FROM ENTREGAS WHERE CD_VENDA=:id" + suffix), {"id": sale_id})
        delivery = self._delivery_row([_record(row) for row in deliveries], branch)
        sales = [_record(row) for row in conn.execute(text("SELECT * FROM VENDAS WHERE CD_VENDA=:id" + suffix), {"id": sale_id})]
        context = self._sale_context(sales, branch, delivery, linked=linked)
        return delivery, sales, context

    def _related_records(self, conn, sale_id, tables=None):
        """Protect CAIXA and other sale-linked payment/fiscal rows, including duplicates."""
        start = monotonic()
        result = related_records.snapshot(conn, sale_id, tables)
        if self._journal and self._journal.diagnostics:
            timing("farmax.guard", start, profile=self._journal.profile, sale=sale_id,
                   phase="before" if tables is None else "after", tables=len(result), queries=len(result.batches))
        return result

    def _verify_projection(self, conn, sale_id, snapshot, desired, statuses, related):
        """Any collateral change aborts the transaction, including logs and receipts."""
        delivery, sales, context = snapshot
        final, final_sales, final_context = self._snapshot(conn, sale_id, linked="item_clocks" in context)
        if final_context != context or any(self._field_value(final, key) != value for key, value in desired.items()):
            raise FarmaxEvidenceError("Persisted delivery projection does not match the requested effect")

        def protect(table, before, after, allowed):
            for field in before:
                if field not in allowed and before[field] != after[field]:
                    # Identify the field for support without logging financial data.
                    raise FarmaxEvidenceError(
                        f"Atualização desfeita: o Farmax alterou o campo protegido {table}.{field.upper()}. "
                        "Confira os gatilhos do banco com o suporte.")

        # TG_AT_ENVIADO_ENTREGAS marks the row for transmission on any update.
        permitted = set(desired)
        if final.get("enviado") == " ":
            permitted.add("enviado")
        protect("ENTREGAS", delivery, final, permitted)
        previous = {_item_key(row): row for row in sales}
        for row in final_sales:
            key = _item_key(row)
            if key not in previous or row["status"] != statuses.get(key, previous[key]["status"]):
                raise FarmaxEvidenceError("Persisted sale-item projection does not match the requested effect")
            protect("VENDAS", previous[key], row, {"status"})
        for table, rows in self._related_records(conn, sale_id, related).items():
            if rows != related[table]:
                raise FarmaxEvidenceError(
                    f"Atualização desfeita: o Farmax alterou registros protegidos em {table}. "
                    "Confira os gatilhos do banco com o suporte.")

    @staticmethod
    def _delivery_row(deliveries, branch):
        if not deliveries:
            raise FarmaxDeliveryMissing("Nenhuma entrega encontrada para esta venda no Farmax.")
        if len(deliveries) > 1:
            raise FarmaxEvidenceError("Mais de uma entrega encontrada para esta venda. Confira as filiais no Farmax.")
        delivery = deliveries[0]
        if normalize_farmax_id(delivery["cd_filial"]) != branch:
            raise FarmaxEvidenceError("Delivery is not in the configured branch")
        return delivery

    @staticmethod
    def _sale_context(sales, branch, delivery=None, *, linked=False):
        if not sales and linked:
            raise FarmaxItemsPending("Aguardando os itens da venda no Farmax.")
        if not sales or any(normalize_farmax_id(row["cd_filial"]) != branch for row in sales):
            raise FarmaxEvidenceError("Sale is missing or ambiguous across branches")
        sale_ids = {normalize_farmax_id(row["cd_venda"]) for row in sales}
        if len(sale_ids) != 1 or (delivery and normalize_farmax_id(delivery["cd_venda"]) not in sale_ids):
            raise FarmaxEvidenceError("Conflicting sale identities")
        keys = [(normalize_farmax_id(row["id_produto"]), normalize_farmax_id(row["ordem"])) for row in sales]
        if len(set(keys)) != len(keys):
            raise FarmaxEvidenceError("Duplicate sale provider keys require review")
        customer = normalize_farmax_id((delivery or sales[0])["cd_cliente"])
        if any(normalize_farmax_id(row["cd_cliente"]) != customer for row in sales):
            raise FarmaxEvidenceError("Sale and delivery customer identities disagree")
        dates = {_day(row["data_caixa"]) for row in sales}
        if len(dates) != 1:
            raise FarmaxEvidenceError("Conflicting sale dates")
        details = {(row["tempendereco"], row["tempreferencia"]) for row in sales}
        if len(details) != 1:
            raise FarmaxItemDetailsPending("Endereço ou referência diferente entre os itens da venda.")
        address, reference = next(iter(details))
        hours = sorted({_clock(row["hora"]).isoformat() for row in sales})
        if len(hours) > 1 and not linked:
            raise FarmaxClocksPending("Horários diferentes entre os itens da venda.")
        hour = hours[0] if len(hours) == 1 else None
        context = {"branch_id": branch, "sale_id": next(iter(sale_ids)), "customer_id": customer,
                   "delivery_date": _day(delivery["data"]).isoformat() if delivery else None,
                   "sale_date": next(iter(dates)).isoformat(), "item_keys": sorted([list(key) for key in keys]),
                   "address": address, "reference": reference, "sale_time": hour}
        if hour is None:
            context["item_clocks"] = hours
        return context

    @staticmethod
    def _ordinary_sale(sales, wait_for_active=False, completing=False, presale_observed=False):
        # C/D/I rows remain in identity/progress snapshots but are never revived.
        # CONCLUIDO and HORAFINAL are checkout-owned, independent of courier return.
        # SP_RETORNA_ENTREGAS excludes type D; it does not whitelist V/P/R/M.
        # Its aggregate total/checkout filters describe a UI list, not permission
        # to project an existing ENTREGAS row from an authoritative Velide route.
        active = []
        for row in sales:
            status = item_status(row["status"], row["concluido"], row["tipo_venda"])
            if status == "UNKNOWN":
                raise FarmaxEvidenceError(
                    "Situação de item não reconhecida (STATUS={!r}, CONCLUIDO={!r}, TIPO_VENDA={!r}, ENTREGA={!r})."
                    .format(row["status"], row["concluido"], row["tipo_venda"], row["entrega"]))
            if status in ACTIVE and row["tipo_venda"] != "D":
                active.append(row)
        # Departure can precede checkout. Only Farmax can close a pré-venda.
        if completing and any(row["status"] in PRESALE_TYPES
                              or (presale_observed and row["concluido"] != "S") for row in active):
            raise FarmaxCheckoutPending("Aguardando a finalização da pré-venda no caixa do Farmax.")
        if not active:
            if wait_for_active:
                raise FarmaxWaitingError("Aguardando itens ativos para entrega no Farmax.")
            raise FarmaxEvidenceError("Sale has no active delivery items; reconcile cancellation")
        return active

    @staticmethod
    def _check_source_context(sale_id, current, expected, legacy_adopted=False):
        """Compare identity, accepting old contexts without the added sale_id.

        Only the journal's proven ORIGINAL-installation adoption can bootstrap
        missing provenance. It does not waive a supplied conflicting identity.
        Item-key changes wait for correlated progress to refresh the payload;
        statuses, sale clocks and ancillary metadata are not stable identity.
        """
        if expected is None or expected == {}:
            if legacy_adopted is True:
                return
            raise FarmaxEvidenceError("Original source provenance is missing")
        if not isinstance(expected, dict):
            raise FarmaxEvidenceError("Invalid original source provenance")
        for field in ("branch_id", "sale_id", "customer_id", "sale_date", "delivery_date", "address"):
            if field == "sale_id" and field not in expected:
                value = sale_id
            elif field not in expected:
                if legacy_adopted is True:
                    continue
                raise FarmaxEvidenceError("Original source identity field is missing: " + field)
            else:
                value = expected[field]
            if field in ("branch_id", "sale_id", "customer_id"):
                value = normalize_farmax_id(value)
            elif field in ("sale_date", "delivery_date"):
                value = _day(value).isoformat()
            if value != current[field]:
                raise FarmaxEvidenceError("Source identity changed since intake: " + field)
        if "item_keys" in expected:
            keys = expected["item_keys"]
            if not isinstance(keys, (list, tuple)) or not keys or any(
                    not isinstance(key, (list, tuple)) or len(key) != 2 for key in keys):
                raise FarmaxEvidenceError("Invalid retained sale item keys")
            normalized = [tuple(normalize_farmax_id(value) for value in key) for key in keys]
            if len(set(normalized)) != len(normalized):
                raise FarmaxEvidenceError("Duplicate retained sale item keys")
            if sorted(normalized) != sorted(tuple(key) for key in current["item_keys"]):
                raise FarmaxItemsPending("Aguardando a conferência dos itens da venda no Farmax.")

    def _checked_snapshot(self, conn, sale_id, payload, lock):
        """Relax destination/clock equality only on an independently proven link.

        The journal supplies the immutable receipt separately from the current
        item ledger. Never infer cancellation, checkout or a new intake time here.
        """
        linked = payload.get("_linked_source")
        snapshot = self._snapshot(conn, sale_id, lock=lock, linked=bool(linked))
        header, sales, actual = snapshot
        expected = payload.get("source_context")
        split = "item_clocks" in actual
        if linked and not isinstance(expected, dict):
            raise FarmaxEvidenceError("Missing original source identity")
        address_changed = linked and actual["address"] != expected.get("address")
        if split or address_changed or payload.get("_reverify"):
            episode = self._episodes(conn, [sale_id]).get(sale_id)
            anchor = payload.get("farmax_episode")
            self.compare_episode(anchor, episode)
            if anchor and not episode:
                raise FarmaxItemsPending("Aguardando confirmação da origem da entrega no Farmax.")
            if not linked:
                raise FarmaxEvidenceError("Missing verified delivery link")
            if not anchor and linked["sale_time"] not in actual.get("item_clocks", [actual["sale_time"]]):
                raise FarmaxClocksPending("Não foi possível confirmar o horário original da venda.")
            # Both sets of keys must agree, including position, even after a
            # progress poll that recorded a partial exchange.
            self._check_source_context(sale_id, actual, dict(linked, address=actual["address"]))
            expected = dict(expected, address=actual["address"])
        else:
            self._check_episode(conn, sale_id, payload)
        self._check_source_context(sale_id, actual, expected, payload.get("legacy_adopted"))
        if linked:
            payload["_destination_change"] = destination_change(header, actual, payload)
            payload["_split_clocks"] = split
            payload["_observed_presale"] = any(item["status"] in PRESALE_TYPES for item in sales)
        return snapshot

    def verify_linked_sale(self, internal, payload):
        payload["_reverify"] = True
        with self._engine.connect() as conn:
            self._start_snapshot(conn)
            header, sales, _ = self._checked_snapshot(conn, int(internal), payload, False)
            self._ordinary_sale(sales)
            return header["status"] in ("S", "R", "V")

    def update_delivery_as_in_route(self, sale_id, driver_id, left_at, historical=False):
        """Legacy clock-only caller; durable callers should use apply_delivery_effect."""
        sale_id = int(normalize_farmax_id(sale_id))
        with self._engine.begin() as conn:
            snapshot = self._snapshot(conn, sale_id, lock=True)
            return self._project(conn, sale_id, snapshot, "IN_ROUTE", driver_id, _clock(left_at), None, True)

    def update_delivery_as_done(self, sale_id, ended_at):
        sale_id = int(normalize_farmax_id(sale_id))
        with self._engine.begin() as conn:
            snapshot = self._snapshot(conn, sale_id, lock=True)
            delivery = snapshot[0]
            if delivery["hora_saida"] is None:
                raise FarmaxWaitingError("Aguardando o horário original de saída da entrega.")
            # A bare clock carries no execution identity. Only the durable
            # writer can replace an existing return with a verified new finish.
            recorded = delivery["status"] == "V" or delivery["hora_chegada"] is not None
            return self._project(conn, sale_id, snapshot, "DONE", delivery["cd_entregador"],
                                 _clock(delivery["hora_saida"]), _clock(ended_at), not recorded)

    def apply_delivery_effect(self, sale_id, payload, source_timezone, authority_check=None):
        """Apply/reconcile an authoritative Velide execution in one transaction.

        Payload: operation IN_ROUTE/DONE, source_context from intake (or journal
        adoption), courier_local_id, aware started_at and, for DONE, completed_at.
        legacy_adopted=True is reserved for journal-proven original installations
        whose mappings predate source_context; other missing provenance fails.
        TIME columns store the original local clocks even across dates; no ERP
        business date, receipt time, cashier or sale-conclusion value is invented.
        """
        return self._delivery_effect(sale_id, payload, source_timezone, apply=True, authority_check=authority_check)

    def observe_delivery_effect(self, sale_id, payload, source_timezone):
        """Read-only diagnosis using the same projection rules as the writer."""
        return self._delivery_effect(sale_id, payload, source_timezone, apply=False)

    def _delivery_effect(self, sale_id, payload, source_timezone, apply, authority_check=None):
        try:
            return self._execute_delivery_effect(sale_id, payload, source_timezone, apply, authority_check)
        except FarmaxEvidenceError:
            raise
        except (ValueError, TypeError, KeyError) as error:
            raise FarmaxEvidenceError("Invalid source provenance: " + str(error)) from error

    def _execute_delivery_effect(self, sale_id, payload, source_timezone, apply, authority_check=None):
        if payload.get("authoritative_projection"):
            return self._execute_projection(sale_id, payload, source_timezone, apply, authority_check)
        sale_id = int(normalize_farmax_id(sale_id))
        expected = payload.get("source_context")
        zone = pytz.timezone(source_timezone)
        def instant(value):
            if not value:
                raise FarmaxEvidenceError("Original occurrence time is missing")
            result = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))
            if result.tzinfo is None:
                raise FarmaxEvidenceError("Occurrence time must be timezone-aware")
            return result.astimezone(zone)
        started = instant(payload.get("started_at"))
        completed = instant(payload["completed_at"]) if payload.get("completed_at") else None
        operation = payload.get("operation")
        if operation not in ("IN_ROUTE", "DONE") or (operation == "DONE" and completed is None):
            raise FarmaxEvidenceError("A supported operation and its original occurrence time are required")
        if completed and completed < started:
            raise FarmaxEvidenceError("Completion precedes departure")
        if apply:
            ledger = ProjectionLedger(self._engine)
            ledger.ensure(receipts_only=True)
        with self._engine.begin() as conn:
            snapshot = self._checked_snapshot(conn, sale_id, payload, apply)
            if authority_check is not None and not authority_check():
                raise FarmaxWaitingError("A situação da rota mudou. Aguardando os dados atuais do Velide.")
            context = snapshot[2]
            # Legacy messages have no application UUID. An execution has one
            # start and one finish, regardless of polling, timezone spelling,
            # mapping changes or a crash before the local acknowledgement.
            replay = False
            if apply:
                scope = digest(["legacy", context["branch_id"], sale_id, context["sale_date"],
                                context["customer_id"], context["delivery_date"]])
                execution = payload.get("execution_id") or started.astimezone(pytz.UTC).isoformat()
                def application_id(action):
                    return str(uuid.uuid5(uuid.NAMESPACE_URL, digest([scope, execution, action])))
                application = application_id(operation)
                replay = ledger.get(conn, application) is not None
                if operation == "IN_ROUTE" and ledger.get(conn, application_id("DONE")):
                    raise FarmaxWaitingError("A conclusão desta rota já foi registrada. A saída não será repetida.")
            result = self._project(conn, sale_id, snapshot, operation, payload.get("courier_local_id"),
                                   started.time(), completed.time() if completed else None, apply and not replay,
                                   presale_observed=(expected or {}).get("presale_observed"), replay=replay)
            if apply and not replay:
                ledger.save(conn, application, scope, sale_id, 0, dict(
                    observation=result, execution_id=execution, started_at=started.isoformat(),
                    completed_at=completed.isoformat() if completed else None,
                    courier_local_id=payload.get("courier_local_id")))
            if authority_check is not None and not authority_check():
                raise FarmaxWaitingError("A situação da rota mudou. A atualização do Farmax será refeita com os dados atuais.")
            return result

    def _execute_projection(self, sale_id, payload, source_timezone, apply, authority_check, *, connection=None):
        """Apply the target and provenance in the caller's receipt transaction, or open one."""
        sale_id = int(normalize_farmax_id(sale_id))
        operation = payload.get("operation")
        if operation not in ("WAITING", "IN_ROUTE", "DONE"):
            raise FarmaxEvidenceError("Unsupported authoritative projection")
        desired = dict(status={"WAITING": "S", "IN_ROUTE": "R", "DONE": "V"}[operation],
                       cd_entregador=None, hora_saida=None, hora_chegada=None)
        if operation != "WAITING":
            courier = int(normalize_farmax_id(payload.get("courier_local_id")))
            if courier <= 0:
                raise FarmaxMappingMissing("A positive courier mapping is required")
            # Historical facts already carry the merchant offset at the
            # original publication, independent of today's settings.
            zone = pytz.timezone(source_timezone) if connection is None else None
            def instant(value):
                result = datetime.fromisoformat(value.replace("Z", "+00:00"))
                if result.tzinfo is None:
                    raise FarmaxEvidenceError("Occurrence time must be timezone-aware")
                return result.astimezone(zone) if zone else result
            started = instant(payload["started_at"])
            completed = instant(payload["completed_at"]) if operation == "DONE" else None
            if completed and completed < started:
                raise FarmaxEvidenceError("Completion precedes departure")
            desired.update(cd_entregador=courier, hora_saida=self._stored_clock(started.time()),
                           hora_chegada=self._stored_clock(completed.time()) if completed else None)
        ledger = ProjectionLedger(self._engine)
        # Startup metadata is committed before preparing dependent writes.
        if connection is None:
            ledger.ensure(install=apply)
        application = payload["application_id"]
        scope = payload["source_scope"]
        generation = payload["generation"]
        with (self._engine.begin() if connection is None else nullcontext(connection)) as conn:
            snapshot = self._checked_snapshot(conn, sale_id, payload, apply)
            delivery, sales, context = snapshot
            if authority_check is not None and not authority_check():
                raise FarmaxWaitingError("A situação da rota mudou. Aguardando os dados atuais do Velide.")
            # A restored Velide delivery can precede commercial restoration in
            # Farmax. Wait without writing or latching an identity-review hold.
            active = self._ordinary_sale(sales, wait_for_active=True, completing=operation == "DONE",
                presale_observed=(payload.get("source_context") or {}).get("presale_observed"))
            if delivery["status"] not in ("S", "R", "V"):
                raise FarmaxEvidenceError("Unsupported delivery lifecycle state")
            before = {field: self._field_value(delivery, field) for field in desired}
            changed = {field: value for field, value in desired.items() if before[field] != value}
            # A poll cannot revoke a local assignment, reopen a return, or
            # repeat a write whose ERP receipt survived a lost SQLite ACK.
            committed = ledger.get(conn, application)
            new_action = payload.get("route_action") is True and committed is None
            # Two observations of the same linked sale, both after acceptance,
            # prove intervening local drift. The courier's business clock alone
            # cannot establish write order. Without such proof the action still
            # has its single application, including after a lost local ACK.
            baseline = payload.get("local_baseline")
            if new_action and changed and baseline and baseline != self._logistics_fields(before):
                return self._preserved_return(before, desired)
            history = ledger.history(conn, scope, sale_id)
            initial = payload.get("initial_projection", True) and not history and committed is None
            if not new_action and changed and not (
                    initial and self._can_catch_up(before, desired)):
                return self._preserved_return(before, desired)
            owned = {}
            for receipt in history:
                for item in receipt["item_changes"]:
                    key = _item_key(item)
                    if key not in owned or item["version"] > owned[key]["version"]:
                        owned[key] = item
            item_changes, partial = [], []
            for row in active:
                key = _item_key(row)
                if operation == "DONE" and row["status"] == "S":
                    item_changes.append(dict(row, before="S", after="V"))
                elif operation != "DONE" and row["status"] == "V":
                    previous = owned.get(key)
                    if (new_action and previous and previous["after"] == "V" and previous["before"] == "S"
                            and ledger.version(conn, row) == previous["version"]):
                        item_changes.append(dict(row, before="V", after="S", expected_version=previous["version"]))
                    else:
                        partial.append("Item return has no exclusive integration provenance")
            if (not new_action and before["status"] == "V" and item_changes
                    and not self._new_return_items(history, payload, item_changes)):
                return self._preserved_return(before, desired)
            if not apply and (changed or item_changes):
                raise FarmaxWaitingError("Aguardando a atualização da entrega no Farmax pelo Velide.")
            # Remember a first matching trip too. Otherwise an audit after
            # a manual reset to an empty S row looks like first-time catch-up.
            save = apply and bool(changed or item_changes or new_action or (initial and operation != "WAITING"))
            if save:
                related = self._related_records(conn, sale_id)
            if apply and changed:
                self._check_departure(conn, context, delivery, desired, changed)
                # Compare every managed field, including NULLs, under the row lock.
                params = dict(changed, id=sale_id, branch=int(context["branch_id"]))
                predicates = []
                for field, value in before.items():
                    params["old_" + field] = value
                    predicates.append(field.upper() + (" IS NULL" if value is None else "=:old_" + field))
                result = conn.execute(text("UPDATE ENTREGAS SET " + ", ".join(
                    field.upper() + "=:" + field for field in changed) +
                    " WHERE CD_VENDA=:id AND CD_FILIAL=:branch AND " + " AND ".join(predicates)), params)
                if result.rowcount != 1:
                    raise FarmaxEvidenceError("Delivery changed concurrently or has ambiguous identity")
            deltas = []
            for row in item_changes if apply else []:
                if "expected_version" in row and ledger.version(conn, row) != row["expected_version"]:
                    partial.append("Item changed during delivery projection; native status preserved")
                    continue
                prior_version = ledger.watch(conn, row)
                params = {key: row[key] for key in KEYS}
                params.update(before=row["before"], after=row["after"])
                result = conn.execute(text("UPDATE VENDAS SET STATUS=:after WHERE " + WHERE +
                                           " AND STATUS=:before AND (TIPO_VENDA IS NULL OR TIPO_VENDA<>'D')"), params)
                if result.rowcount != 1:
                    raise FarmaxEvidenceError("Sale item changed concurrently or has ambiguous identity")
                written_version = ledger.version(conn, row)
                if written_version is None or written_version <= prior_version:
                    raise FarmaxEvidenceError("Item provenance trigger did not record the write")
                deltas.append(dict({key: row[key] for key in KEYS}, before=row["before"],
                                   after=row["after"], version=written_version))
            observation = {"WAITING": "WAITING_FIELDS_MATCH", "IN_ROUTE": "DEPARTURE_FIELDS_MATCH",
                           "DONE": "COMPLETED_FIELDS_MATCH"}[operation]
            receipt = dict(observation=observation, outcome="PARTIAL" if partial else "MATCHED",
                           reason="; ".join(sorted(set(partial))) or None, before=before,
                           after=desired, item_changes=deltas, source_context=context,
                           execution_id=payload.get("execution_id"), execution_revision=payload.get("execution_revision"),
                           started_at=payload.get("started_at"), completed_at=payload.get("completed_at"),
                            revision=payload.get("revision"), projection_version=1)
            if payload.get("action_reason"):
                receipt["action_reason"] = payload["action_reason"]
            if save:
                # Consume a new action even when Farmax already matched. A
                # crash before SQLite ACK must not authorize a later overwrite.
                # A retried committed application may encounter newer ERP drift.
                # Preserve its original receipt and record the repair separately.
                if committed:
                    receipt["recovery_of"] = application
                    application = str(uuid.uuid4())
                ledger.save(conn, application, scope, sale_id, generation, receipt)
                self._verify_projection(conn, sale_id, snapshot, desired,
                                        {_item_key(row): row["after"] for row in deltas}, related)
            if authority_check is not None and not authority_check():
                raise FarmaxWaitingError("A situação da rota mudou. Aguardando os dados atuais do Velide.")
            return dict(receipt, application_id=application)

    @staticmethod
    def _logistics_fields(row):
        return [row["status"], normalize_farmax_id(row["cd_entregador"]) if row["cd_entregador"] else None,
                *[_clock(row[key]).isoformat() if row[key] is not None else None
                  for key in ("hora_saida", "hora_chegada")]]

    @staticmethod
    def _can_catch_up(before, desired):
        """Bootstrap an unassigned sale or finish its matching open departure."""
        if desired["status"] == "S" or before["hora_chegada"] is not None:
            return False
        if before["status"] == "S":
            return before["cd_entregador"] in (None, 0) and before["hora_saida"] is None
        return (before["status"] == "R" and desired["status"] == "V"
                and before["cd_entregador"] == desired["cd_entregador"]
                and before["hora_saida"] == desired["hora_saida"])

    @staticmethod
    def _new_return_items(history, payload, changes):
        """A matched, previously synced trip can still acquire new sale items."""
        completed = [receipt for receipt in history
                     if receipt["after"]["status"] == "V" and receipt["execution_id"] == payload["execution_id"]]
        known = {tuple(key) for receipt in completed for key in receipt["source_context"]["item_keys"]}
        return bool(known) and all(
            (normalize_farmax_id(row["id_produto"]), normalize_farmax_id(row["ordem"])) not in known
            for row in changes)

    @staticmethod
    def _preserved_return(before, desired):
        def details(fields):
            if fields["status"] == "S" and fields["cd_entregador"] is None and fields["hora_saida"] is None:
                return "aguardando saída"
            code = fields["cd_entregador"]
            courier = normalize_farmax_id(code) if code is not None else "—"
            return (f"entregador {courier}, saída {fields['hora_saida'] or '—'}, "
                    f"retorno {fields['hora_chegada'] or '—'}")

        reason = ("O Farmax manteve a situação dos itens da venda." if before == desired else
                  f"Farmax: {details(before)}.\nVelide: {details(desired)}.")
        return dict(observation="RETURN_PRESERVED", outcome="RETURN_PRESERVED", reason=reason,
                    before=before, after=before, item_changes=[])

    @staticmethod
    def _stored_clock(value):
        # Firebird TIME has 100-microsecond precision. Truncate deterministically
        # so replay of the original Velide instant matches the persisted value.
        return value.replace(microsecond=(value.microsecond // 100) * 100)

    @staticmethod
    def _field_value(row, field):
        value = row[field]
        return _clock(value) if value is not None and field.startswith("hora_") else value

    def _project(self, conn, sale_id, snapshot, operation, courier, started, completed, apply,
                 presale_observed=False, replay=False):
        delivery, sales, context = snapshot
        if courier is None or not str(courier).strip():
            raise FarmaxMappingMissing("Verified historical courier mapping is missing")
        courier = int(normalize_farmax_id(courier))
        if courier <= 0:
            raise FarmaxMappingMissing("A positive courier mapping is required")
        started = self._stored_clock(started)
        completed = self._stored_clock(completed) if completed else None
        status = delivery["status"]
        if status not in ("S", "R", "V"):
            raise FarmaxEvidenceError("Unsupported delivery lifecycle state")
        # An ERP return alone is never a synthetic Velide route completion.
        finish = operation == "DONE" or (not apply and status == "V" and completed is not None)
        active = self._ordinary_sale(sales, completing=finish, presale_observed=presale_observed)
        if status == "V" and not finish:
            raise FarmaxReturnRecorded("Retorno registrado no Farmax. Aguardando a confirmação da entrega pelo Velide.")
        target = "V" if finish else "R"
        # Compare with recorded Velide facts even for a populated manual return.
        # A departure-only observation never supplies a physical return.
        desired = {"status": target, "cd_entregador": courier, "hora_saida": started}
        if finish:
            desired["hora_chegada"] = completed
        changed = {field: value for field, value in desired.items()
                   if self._field_value(delivery, field) != value}
        pending_items = [row for row in active if row["status"] != "V"] if finish else []
        if not apply and (changed or pending_items):
            if replay:
                raise FarmaxWaitingError("A ação do Velide já foi registrada. Os dados atuais do Farmax foram preservados.")
            raise FarmaxWaitingError("Aguardando a atualização da entrega no Farmax pelo Velide.")
        if apply and (changed or pending_items):
            related = self._related_records(conn, sale_id)
        if apply and changed:
            self._check_departure(conn, context, delivery, desired, changed)
            params = dict(changed, id=sale_id, branch=int(context["branch_id"]), old_status=status)
            result = conn.execute(text("UPDATE ENTREGAS SET " + ", ".join(field.upper() + "=:" + field for field in changed)
                                       + " WHERE CD_VENDA=:id AND CD_FILIAL=:branch AND STATUS=:old_status"), params)
            if result.rowcount != 1:
                raise FarmaxEvidenceError("Delivery changed concurrently or has ambiguous identity")
        if apply and pending_items:
            # Native ordering: delivery first, then reload/apply each sale item.
            current = [_record(row) for row in conn.execute(text("SELECT " + self.SALE_FIELDS + " FROM VENDAS WHERE CD_VENDA=:id"), {"id": sale_id})]
            if self._sale_context(current, context["branch_id"], delivery, linked="item_clocks" in context) != context:
                raise FarmaxEvidenceError("Sale identity changed during delivery update")
            for row in self._ordinary_sale(current, completing=True, presale_observed=presale_observed):
                if row["status"] == "V":
                    continue
                type_predicate = "TIPO_VENDA IS NULL" if row["tipo_venda"] is None else "TIPO_VENDA=:sale_type"
                result = conn.execute(text("UPDATE VENDAS SET STATUS='V' WHERE CD_VENDA=:id AND CD_FILIAL=:branch "
                                           "AND ID_PRODUTO=:item AND ORDEM=:position AND STATUS=:old_status AND " + type_predicate),
                                      {"id": sale_id, "branch": int(context["branch_id"]), "item": row["id_produto"],
                                       "position": row["ordem"], "old_status": row["status"], "sale_type": row["tipo_venda"]})
                if result.rowcount != 1:
                    raise FarmaxEvidenceError("Sale item changed concurrently or has ambiguous identity")
        if apply and (changed or pending_items):
            self._verify_projection(conn, sale_id, snapshot, desired,
                                    {_item_key(row): "V" for row in pending_items}, related)
        return "COMPLETED_FIELDS_MATCH" if finish else "DEPARTURE_FIELDS_MATCH"

    def _sale_batches(self, conn, sale_ids, include_address=False):
        """Read complete sale groups in request order, including missing IDs."""
        ids = list(dict.fromkeys(int(normalize_farmax_id(value)) for value in sale_ids))
        for start in range(0, len(ids), 100):
            batch = ids[start:start + 100]
            placeholders, params = self._build_in_clause_params(batch)
            predicate = " WHERE CD_VENDA IN (" + placeholders + ")"

            # A join would multiply items for duplicate headers; filtering by
            # branch in SQL would hide collisions that must remain inconclusive.
            def grouped(query):
                groups = defaultdict(list)
                started = monotonic()
                for row in conn.execute(text(query + predicate), params):
                    item = _record(row)
                    groups[int(normalize_farmax_id(item["cd_venda"]))].append(item)
                if self._journal and self._journal.diagnostics:
                    timing("farmax.select", started, table=query.split()[-1], profile=self._journal.profile,
                           rows=sum(map(len, groups.values())), sales=len(batch), first=batch[0])
                return groups

            sales = grouped("SELECT " + self.SALE_FIELDS + " FROM VENDAS")
            fields = self.DELIVERY_FIELDS + (",ENDERECO" if include_address else "")
            deliveries = grouped("SELECT " + fields + " FROM ENTREGAS")
            yield [(key, sales[key], deliveries[key]) for key in batch]

    def fetch_sales_statuses_by_id(self, cd_vendas: Tuple[float, ...]) -> List[FarmaxSale]:
        if not cd_vendas:
            return []
        read_started = perf_counter()
        with self._engine.connect() as conn:
            branch = self._branch(conn)
            result = []
            for sale_id, items, delivery_rows in chain.from_iterable(self._sale_batches(conn, cd_vendas)):
                logs = []
                # Item changes do not require delivery logs. Read removal logs
                # only for absent deliveries (legacy tables may lack an index).
                if self.log_available and not delivery_rows:
                    query = self._bounded_log_query("CD_VENDA=:id", descending=True)
                    logs = [_record(row) for row in conn.execute(query, {"id": sale_id})]
                complete = bool(items) and len(delivery_rows) <= 1
                context = None
                try:
                    context = self._sale_context(items, branch, delivery_rows[0] if delivery_rows else None)
                    complete = complete and all(normalize_farmax_id(row["cd_filial"]) == branch for row in delivery_rows)
                except (ValueError, TypeError, KeyError) as error:
                    complete = False
                    issue = getattr(error, "kind", "SOURCE_CONFLICT")
                else:
                    issue = None
                deleted = False
                if complete and context is not None and not delivery_rows and logs:
                    try:
                        latest = DeliveryLog.model_validate(logs[0])
                        sale_start = datetime.combine(_day(context["sale_date"]), _clock(context["sale_time"]))
                        deleted = (latest.action == "DELETE" and latest.log_date >= sale_start
                                   and sum(row.get("id") == latest.id for row in logs) == 1)
                    except (ValueError, TypeError):
                        pass
                pending = (complete and len(delivery_rows) == 1 and delivery_rows[0]["status"] == "S"
                           and delivery_rows[0]["hora_saida"] is None and delivery_rows[0]["hora_chegada"] is None)
                logistics = None
                if complete and delivery_rows:
                    try:
                        logistics = (read_started, self._logistics_fields(delivery_rows[0]))
                    except (ValueError, TypeError):
                        pass  # Malformed clocks are not evidence of a later edit.
                for row in items or [{"cd_venda": sale_id, "status": None, "item_present": False}]:
                    try:
                        result.append(FarmaxSale.model_validate(dict(row, delivery_exists=bool(delivery_rows),
                            delivery_deleted=deleted, pending_delivery=pending and row.get("entrega") == "S",
                            evidence_complete=complete, removal_evidence=logs, logistics_read=logistics,
                            read_issue=issue,
                            source_context=context, snapshot_item_count=len(items))))
                    except ValidationError:
                        # Keep an invalid sentinel in this sale's complete group;
                        # never classify only the valid remainder as a whole sale.
                        result.append(FarmaxSale(cd_venda=sale_id, status=None, evidence_complete=False))
            return result

    def _check_episode(self, conn, sale_id, payload):
        expected = payload.get("farmax_episode")
        if expected:
            self.compare_episode(expected, self._episodes(conn, [sale_id]).get(sale_id))

    @staticmethod
    def compare_episode(expected, observed):
        # Existing installations may have no retained INSERT. Deletion or
        # multiple creations are positive evidence, not a missing optional log.
        if "CONFLICT" in (expected, observed) or (expected and observed and expected != observed):
            raise FarmaxEvidenceError("O histórico de criação da entrega mudou. Confira a venda no Farmax.")

    def check_dispatch_identity(self, internal, delivery, expected, episode):
        self.compare_episode(episode, delivery.episode)
        self._check_source_context(internal, delivery.source_context, expected)

    def _episodes(self, conn, sale_ids):
        """All numbered creation/removal evidence, independent of cursor and commit order."""
        if not self.log_available or not self.capture_verified:
            return {}
        placeholders, params = self._build_in_clause_params(sale_ids)
        groups = defaultdict(list)
        query = text("SELECT CD_VENDA,ID,ACTION,LOGDATE FROM DELIVERYLOG WHERE CD_VENDA IN ("
                     + placeholders + ") AND ACTION IN ('INSERT','DELETE')")
        for sale, key, action, stamp in conn.execute(query, params):
            groups[sale].append((key, action, stamp))
        anchors = {}
        for sale, events in groups.items():
            if len(events) == 1 and events[0][1] == "INSERT":
                key, _, stamp = events[0]
                try:
                    log = DeliveryLog(id=key, cd_venda=sale, action="INSERT", logdate=stamp)
                    if log.id > 0:
                        anchors[sale] = f"{log.id}:{log.log_date.isoformat()}"
                except ValidationError:
                    continue
            else:
                anchors[sale] = "CONFLICT"
        return anchors

    def _detail_groups(self, conn, ids, branch, include_address, *, qualify=False):
        """Contacts belong to the local branch. Keep multiple matches for review."""
        for batch in self._sale_batches(conn, ids, include_address):
            episodes = self._episodes(conn, [key for key, _, _ in batch]) if qualify else {}
            customers = {headers[0]["cd_cliente"] for _, _, headers in batch
                         if len(headers) == 1 and headers[0]["cd_filial"] == int(branch)
                         and headers[0]["cd_cliente"] is not None}
            contacts = defaultdict(list)
            if customers:
                placeholders, params = self._build_in_clause_params(customers)
                params["branch"] = int(branch)
                query = text("SELECT CD_CLIENTE,FONE FROM CLIENTES WHERE CD_FILIAL=:branch "
                             "AND CD_CLIENTE IN (" + placeholders + ")")
                for customer, phone in conn.execute(query, params):
                    contacts[customer].append(phone)
            for key, sales, headers in batch:
                yield key, sales, headers, contacts, episodes.get(key)

    @staticmethod
    def _details(sales, delivery, phones, context, episode):
        if any(item_status(row["status"], row["concluido"], row["tipo_venda"]) in PRESALE_TYPES
               for row in sales):
            context["presale_observed"] = True
        contacts = phones[delivery["cd_cliente"]]
        if len(contacts) > 1:
            raise FarmaxEvidenceError("Ambiguous composite customer identity")
        address = (delivery.get("endereco") or "").strip() or (context["address"] or "").strip()
        if not address:
            raise FarmaxEvidenceError("Missing delivery address")
        data = dict(delivery, tempendereco=address, tempreferencia=context["reference"], hora=context["sale_time"],
                    fone=contacts[0] if contacts else None, source_context=context, episode=episode)
        return FarmaxDelivery.model_validate(data)

    def _start_snapshot(self, conn):
        # fdb defaults to READ COMMITTED. The header, all item rows and the
        # creation/removal evidence must describe one database snapshot.
        if self._engine.dialect.name.startswith("firebird"):
            import fdb
            conn.connection.driver_connection.begin(tpb=bytes([
                fdb.isc_tpb_version3, fdb.isc_tpb_read, fdb.isc_tpb_nowait, fdb.isc_tpb_concurrency]))
        elif self._engine.dialect.name == "sqlite":
            conn.exec_driver_sql("BEGIN")

    def dispatch_snapshot(self, internal):
        """One fresh full-sale read. No Firebird connection escapes to the transport."""
        with self._engine.connect() as conn:
            self._start_snapshot(conn)
            branch, street = self._detail_source(conn)
            group, = self._detail_groups(conn, (int(internal),), branch, street, qualify=True)
            _, sales, headers, phones, episode = group
            delivery = self._delivery_row(headers, branch)
            context = self._sale_context(sales, branch, delivery)
            details = self._details(sales, delivery, phones, context, episode)
            status = delivery["status"]
            if status in ("R", "V"):
                return details, status
            if status != "S" or delivery["hora_saida"] is not None or delivery["hora_chegada"] is not None:
                raise FarmaxEvidenceError("Situação, saída ou retorno incompatível com uma entrega pendente.")
            # Use the same item rules as intake, including valid open pre-sales.
            self._ordinary_sale(sales)
            return details, status

    def fetch_deliveries_by_id(self, cd_vendas, pending_only=True):
        if not cd_vendas:
            return []
        valid = []
        since = self._journal.farmax_since if pending_only and self._journal else None
        with self._engine.connect() as conn:
            qualify = bool(pending_only and self._journal and self._journal.farmax_dispatch)
            if qualify:
                self._start_snapshot(conn)
            branch, include_address = self._detail_source(conn)
            for sale_id, sales, headers, phones, episode in self._detail_groups(
                    conn, cd_vendas, branch, include_address, qualify=qualify):
                try:
                    delivery = self._delivery_row(headers, branch)
                    context = self._sale_context(sales, branch, delivery)
                    if pending_only:
                        # Also fence old SyncSource retries and overlapping log
                        # pages. Restoration of an existing mapping is separate.
                        timestamp = intake_timestamp(_day(context["delivery_date"]), _day(context["sale_date"]),
                                                     _clock(context["sale_time"]))
                        if since and timestamp < since:
                            self._journal.exclude_before_intake("farmax:" + normalize_farmax_id(sale_id), timestamp)
                            continue
                        if self._journal and delivery["status"] in ("R", "V"):
                            self._journal.remember_history(normalize_farmax_id(sale_id), delivery["status"],
                                created=timestamp.isoformat(), episode=episode, departure=delivery.get("hora_saida"),
                                arrival=delivery.get("hora_chegada"))
                            continue
                        if delivery["status"] != "S":
                            raise FarmaxEvidenceError("Source delivery is no longer pending")
                        self._ordinary_sale(sales)
                    valid.append(self._details(sales, delivery, phones, context, episode))
                except (ValueError, TypeError) as error:
                    if isinstance(error, ValidationError):
                        # A pydantic exception can include the complete input row.
                        error = FarmaxEvidenceError("Invalid delivery details")
                        if not self._journal:
                            raise error from None
                    if not self._journal:
                        raise
                    if pending_only and not self._journal.resolve_source("farmax:" + normalize_farmax_id(sale_id), str(error)):
                        continue
                    if pending_only and isinstance(error, FarmaxDeliveryMissing):
                        self.logger.info("Pedido %s: %s Aguardando nova consulta.", normalize_farmax_id(sale_id), error)
                        continue
                    if not pending_only and not self._journal.restore_problem(normalize_farmax_id(sale_id), error):
                        continue
                    reason = {
                        "Sale has no active delivery items; reconcile cancellation":
                            "Venda sem itens ativos para entrega. Confira o cancelamento no Farmax.",
                        "Source delivery is no longer pending": "A entrega não está mais pendente no Farmax.",
                        "Horários diferentes entre os itens da venda.":
                            "Confira os horários dos itens no Farmax.",
                        "Endereço ou referência diferente entre os itens da venda.":
                            "Confira o endereço e a referência dos itens no Farmax.",
                        "Missing delivery address":
                            "Informe o endereço da entrega no Farmax.",
                        "Ambiguous composite customer identity":
                            "Confira o cadastro do cliente na filial do Farmax.",
                        "Sale and delivery customer identities disagree":
                            "Confira se a venda e a entrega têm o mesmo cliente no Farmax.",
                        "Conflicting sale dates": "Confira as datas dos itens da venda no Farmax.",
                    }.get(str(error), "Confira os dados da venda e dos itens no Farmax.")
                    if isinstance(error, FarmaxDeliveryMissing):
                        reason = "Entrega não encontrada. Confira a venda no Farmax."
                    elif str(error).startswith("Mais de uma entrega"):
                        reason = "Há mais de uma entrega para esta venda. Confira as filiais no Farmax."
                    message = f"Pedido {normalize_farmax_id(sale_id)}: {reason}"
                    self.logger.error("%s | %s", message, error, extra={"user_message": message})
        return valid

    def _read_logs(self, predicate, params):
        if not self.log_available:
            return []
        if self._journal and self._journal.farmax_since:
            predicate += " AND LOGDATE >= :intake_start"
            params["intake_start"] = self._journal.farmax_since
        with self._engine.connect() as conn:
            rows = [_record(row) for row in conn.execute(self._bounded_log_query(predicate), params)]
        valid = []
        ids = [row.get("id") for row in rows]
        for row in rows:
            try:
                if ids.count(row.get("id")) != 1:
                    raise ValueError("Duplicate log IDs: ordering is unqualified")
                valid.append(DeliveryLog.model_validate(row))
            except (ValueError, TypeError) as error:
                if not self._journal:
                    raise
                key = "invalid-log:" + str(row.get("id"))
                self._journal.observe_source([(key, row)])
                self._journal.resolve_source(key, str(error))
        return valid

    def fetch_recent_changes(self, last_check_time):
        return self._read_logs("LOGDATE >= :since", {"since": last_check_time})

    def fetch_recent_changes_by_id(self, last_id):
        return self._read_logs("ID > :id", {"id": max(0, last_id - 100)})

    def _bounded_log_query(self, predicate, descending=False):
        prefix = "FIRST 500 " if self._engine.dialect.name.startswith("firebird") else ""
        suffix = "" if prefix else " LIMIT 500"
        return text("SELECT " + prefix + "ID,CD_VENDA,ACTION,LOGDATE FROM DELIVERYLOG WHERE " + predicate
                    + " ORDER BY ID" + (" DESC" if descending else "") + suffix)

    def fetch_pending_ids(self, after_id=0):
        prefix = "FIRST 100 " if self._engine.dialect.name.startswith("firebird") else ""
        suffix = "" if prefix else " LIMIT 100"
        params = {"after_id": after_id}
        predicate = "STATUS='S' AND CD_VENDA>:after_id"
        if self._journal and self._journal.farmax_since:
            predicate += " AND DATA>=:intake_start"
            params["intake_start"] = self._journal.farmax_since.date()
        with self._engine.connect() as conn:
            self._branch(conn)
            query = text("SELECT " + prefix + "DISTINCT CD_VENDA FROM ENTREGAS WHERE "
                         + predicate + " ORDER BY CD_VENDA" + suffix)
            return [row[0] for row in conn.execute(query, params)]

    def _courier_predicate(self, conn, notify=False):
        if self._engine.dialect.name == "sqlite":
            metadata = "SELECT 1 FROM pragma_table_info('VENDEDORES') WHERE upper(name)='VENDEOUTRALOJA'"
        else:
            metadata = ("SELECT 1 FROM RDB$RELATION_FIELDS WHERE RDB$RELATION_NAME='VENDEDORES' "
                        "AND RDB$FIELD_NAME='VENDEOUTRALOJA'")
        branches = "CD_FILIAL=:branch"
        if conn.execute(text(metadata)).first():
            branches += " OR VENDEOUTRALOJA='S'"
        elif notify:
            message = "O Farmax não possui o campo VENDEOUTRALOJA. Apenas entregadores da filial local estão disponíveis."
            self.logger.warning(message, extra={"user_message": message})
        return "TIPO_FUNCIONARIO='E' AND STATUS='A' AND (" + branches + ")"

    def _check_departure(self, conn, context, delivery, desired, changed):
        # A pending row can already contain the selected code. Check the
        # departure itself, but do not disqualify a historical return or undo.
        if desired["cd_entregador"] is not None and (
                delivery["status"] == "S" or "cd_entregador" in changed or "hora_saida" in changed):
            self._require_courier(conn, context["branch_id"], desired["cd_entregador"])

    def _require_courier(self, conn, branch, code):
        # Lock all records for the code, even a hidden namesake. A single
        # CD_ENTREGADOR cannot identify which branch's record was intended.
        sql = ("SELECT CASE WHEN CD_FILIAL IS NOT NULL AND " + self._courier_predicate(conn) +
               " THEN 1 ELSE 0 END FROM VENDEDORES WHERE CD_VENDEDOR=:code")
        if self._engine.dialect.name.startswith("firebird"):
            sql += " WITH LOCK"
        matches = conn.execute(text(sql), {"branch": int(branch), "code": code}).fetchall()
        if code <= 0 or len(matches) != 1 or not matches[0][0]:
            raise FarmaxMappingMissing(
                "Confira o código, a situação e a autorização do entregador para esta filial no Farmax.")

    def fetch_deliverymen(self):
        with self._engine.connect() as conn:
            branch = self._branch(conn)
            sql = """SELECT v.CD_VENDEDOR, v.NOME, v.CD_FILIAL,
                (SELECT COUNT(*) FROM VENDEDORES other WHERE other.CD_VENDEDOR=v.CD_VENDEDOR)
                FROM VENDEDORES v WHERE """ + self._courier_predicate(conn, notify=True)
            couriers = []
            for code, name, home, matches in conn.execute(text(sql + " ORDER BY v.NOME,v.CD_VENDEDOR"),
                                                          {"branch": int(branch)}):
                try:
                    key = normalize_farmax_id(code)
                    home = normalize_farmax_id(home)
                    if matches != 1 or int(key) <= 0:
                        raise ValueError
                except ValueError:
                    message = "Código de entregador duplicado ou inválido. Confira os cadastros das filiais no Farmax."
                    self.logger.warning(message, extra={"user_message": message})
                    continue
                couriers.append(FarmaxDeliveryman(cd_vendedor=key, nome=name,
                                                   shared_branch=home if home != branch else None))
            return couriers
