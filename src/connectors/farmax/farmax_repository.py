from datetime import datetime, time
import logging
from textwrap import dedent
from typing import List, Tuple
from pydantic import ValidationError

from sqlalchemy import text, Engine
from sqlalchemy.exc import SQLAlchemyError
from models.farmax_models import (
    DeliveryLog,
    FarmaxDelivery,
    FarmaxDeliveryman,
    FarmaxSale,
)
from services.integration_recovery import RecoveryBlocked, digest, recorded_time


class FarmaxRepository:
    LOG_TABLE_NAME = "DELIVERYLOG"

    def __init__(self, engine: Engine):
        self.logger = logging.getLogger(__name__)
        self._engine = engine

    def _build_in_clause_params(self, values: Tuple) -> Tuple[str, dict]:
        """Builds placeholders and params for an IN clause."""
        if not values:
            # Return a clause that will result in an empty query
            # Using "1=0" is a common trick, but might not be
            # necessary if you already check for empty.
            # Here, we'll just return for the existing check.
            return "", {}

        placeholders = ", ".join([f":v{i}" for i in range(len(values))])
        params = {f"v{i}": v for i, v in enumerate(values)}
        return placeholders, params

    def apply_integration_effect(self, effect, driver_id=None):
        """Atomic ERP receipt + writes; retry verifies an uncertain prior commit.

        VELIDE_EFFECT_RECEIPTS must be installed by the deployment migration.
        Do not infer receipt existence from the sale's current status.
        """
        if effect.get("origin") != "CONVENTIONAL":
            raise RecoveryBlocked("Administrative outcomes cannot update Farmax")
        if effect.get("type") not in ("START_ROUTE", "COMPLETE_DELIVERY"):
            raise RecoveryBlocked("Unsupported Farmax effect")
        if not all(effect.get(key) for key in (
            "effectKey", "sourceEventId", "deliveryId", "routeId", "executionId",
        )):
            raise RecoveryBlocked("Missing canonical execution identity")
        physical_time = recorded_time(effect["occurredAt"]).time()
        payload_hash = digest(effect)
        with self._engine.begin() as conn:
            receipt = conn.execute(text(
                "SELECT PAYLOAD_HASH FROM VELIDE_EFFECT_RECEIPTS WHERE EFFECT_KEY=:key"
            ), {"key": effect["effectKey"]}).fetchone()
            if receipt:
                if receipt[0].strip() != payload_hash:
                    raise RecoveryBlocked("ERP effect identity/payload mismatch")
                return
            # A duplicate concurrent transaction fails here, before business writes.
            # Its retry observes the first transaction's committed receipt.
            conn.execute(text(
                "INSERT INTO VELIDE_EFFECT_RECEIPTS(EFFECT_KEY,PAYLOAD_HASH) "
                "VALUES(:key,:payload)"
            ), {"key": effect["effectKey"], "payload": payload_hash})
            params = {"sale_id": effect["internalId"], "time": physical_time}
            if effect["type"] == "START_ROUTE":
                if driver_id is None:
                    raise RecoveryBlocked("Missing local courier mapping")
                params["driver"] = driver_id
                result = conn.execute(text(
                    "UPDATE ENTREGAS SET CD_ENTREGADOR=:driver,HORA_SAIDA=:time,"
                    "STATUS='R' WHERE CD_VENDA=:sale_id"
                ), params)
                if result.rowcount != 1:
                    raise RecoveryBlocked("Expected exactly one ENTREGAS identity")
            else:
                result = conn.execute(text(
                    "UPDATE ENTREGAS SET HORA_CHEGADA=:time,STATUS='V' "
                    "WHERE CD_VENDA=:sale_id"
                ), params)
                if result.rowcount != 1:
                    raise RecoveryBlocked("Expected exactly one ENTREGAS identity")
                result = conn.execute(text(
                    "UPDATE VENDAS SET CONCLUIDO='S',STATUS='V',HORAFINAL=:time "
                    "WHERE CD_VENDA=:sale_id"
                ), params)
                if result.rowcount < 1:
                    raise RecoveryBlocked("Missing VENDAS rows; effect rolled back")

    def verify_integration_effect(self, effect):
        with self._engine.connect() as conn:
            receipt = conn.execute(text(
                "SELECT PAYLOAD_HASH FROM VELIDE_EFFECT_RECEIPTS WHERE EFFECT_KEY=:key"
            ), {"key": effect["effectKey"]}).fetchone()
        if not receipt:
            return None
        if receipt[0].strip() != digest(effect):
            raise RecoveryBlocked("ERP receipt payload differs from legacy obligation")
        return True

    def update_delivery_as_in_route(
        self, sale_id: float, driver_id: float, left_at: time
    ):
        """
        Updates the delivery status to 'R' (Route) and assigns the driver.
        """
        query = text(
            "UPDATE ENTREGAS SET CD_ENTREGADOR = :man_id, HORA_SAIDA = :time, "
            "STATUS = 'R' WHERE CD_VENDA = :sale_id"
        )
        params = {"man_id": driver_id, "time": left_at, "sale_id": sale_id}

        try:
            with self._engine.begin() as conn:
                conn.execute(query, params)
        except SQLAlchemyError:
            self.logger.exception(
                f"Falha ao atualizar entrega {sale_id} para 'Em Rota'."
            )
            raise
        except Exception:
            self.logger.exception(
                f"Erro inesperado ao atualizar entrega {sale_id} para Em Rota."
            )
            raise

    def update_delivery_as_done(self, sale_id: float, ended_at: time):
        """
        Atomically updates a delivery to 'Done' status in both ENTREGAS and VENDAS.
        """
        update_entregas_query = text(
            "UPDATE ENTREGAS SET HORA_CHEGADA = :time, STATUS = 'V' "
            "WHERE CD_VENDA = :sale_id"
        )
        update_vendas_query = text(
            "UPDATE VENDAS SET CONCLUIDO = 'S', STATUS = 'V', HORAFINAL = :time "
            "WHERE CD_VENDA = :sale_id"
        )
        params = {"time": ended_at, "sale_id": sale_id}

        try:
            with self._engine.begin() as conn:
                conn.execute(update_entregas_query, params)
                conn.execute(update_vendas_query, params)
        except SQLAlchemyError:
            self.logger.exception(f"Falha ao finalizar entrega {sale_id}.")
            raise
        except Exception:
            self.logger.exception(f"Erro inesperado ao finalizar entrega {sale_id}.")
            raise

    def fetch_sales_statuses_by_id(
        self, cd_vendas: Tuple[float, ...]
    ) -> List[FarmaxSale]:
        """
        Fetches the status for a given list of sale IDs.
        Returns an empty list if no IDs are provided.
        """
        # Handle empty IN-clause
        if not cd_vendas:
            return []

        placeholders, params = self._build_in_clause_params(cd_vendas)

        query = text(
            f"SELECT CD_VENDA, STATUS FROM VENDAS "
            f"WHERE CD_VENDA IN ({placeholders}) "
            f"ORDER BY CD_VENDA DESC"
        )

        with self._engine.connect() as conn:
            result = conn.execute(query, params)
            rows = result.fetchall()
            row_dicts = [
                {k.lower(): v for k, v in row._mapping.items()} for row in rows
            ]
            return [FarmaxSale.model_validate(row_dict) for row_dict in row_dicts]

    def fetch_deliveries_by_id(
        self, cd_vendas: Tuple[float, ...]
    ) -> List[FarmaxDelivery]:
        """
        Fetches detailed delivery info from both ENTREGAS and VENDAS
        in a single query.
        """
        if not cd_vendas:
            return []

        placeholders, params = self._build_in_clause_params(cd_vendas)

        # This query merges the logic from both functions
        query_str = dedent(f"""
            SELECT
                E.CD_VENDA,
                E.NOME,
                E.HORA_SAIDA,
                E.BAIRRO,
                E.DATA,
                V_Details.HORA,
                V_Details.TEMPENDERECO,
                V_Details.TEMPREFERENCIA,
                C.FONE
            FROM
                ENTREGAS E
            LEFT JOIN (
                -- This is the entire 'enhance' subquery to find the primary VENDAS row
                SELECT
                    V1.CD_VENDA,
                    V1.HORA,
                    V1.TEMPENDERECO,
                    V1.TEMPREFERENCIA
                    -- Note: If CD_CLIENTE is on VENDAS instead of ENTREGAS,
                    -- you would add V1.CD_CLIENTE here and join C to V_Details later.
                FROM
                    VENDAS V1
                JOIN (
                    SELECT
                        V_inner.CD_VENDA,
                        MIN(V_inner.RDB$DB_KEY) AS unique_row_key
                    FROM
                        VENDAS V_inner
                    JOIN (
                        SELECT
                            CD_VENDA,
                            MIN(CD_PRODUTO) AS first_sale
                        FROM
                            VENDAS
                        WHERE
                            CD_VENDA IN ({placeholders}) -- Filter subquery
                        GROUP BY
                            CD_VENDA
                    ) V2
                        ON V_inner.CD_VENDA = V2.CD_VENDA
                    AND V_inner.CD_PRODUTO = V2.first_sale
                    GROUP BY
                        V_inner.CD_VENDA
                ) V3
                    ON V1.RDB$DB_KEY = V3.unique_row_key
            ) AS V_Details ON E.CD_VENDA = V_Details.CD_VENDA
            
            -- vvv 2. ADDED THIS JOIN vvv
            LEFT JOIN CLIENTES C ON E.CD_CLIENTE = C.CD_CLIENTE
            
            WHERE
                E.STATUS = 'S' AND E.CD_VENDA IN ({placeholders}) -- Filter main query
            ORDER BY
                E.CD_VENDA DESC
        """)

        with self._engine.connect() as conn:
            result = conn.execute(text(query_str), params)
            rows = result.fetchall()
            row_dicts = [
                {k.lower(): v for k, v in row._mapping.items()} for row in rows
            ]

            # Directly convert the complete rows to Pydantic models
            return [FarmaxDelivery.model_validate(row_dict) for row_dict in row_dicts]

    def fetch_recent_changes(self, last_check_time: datetime) -> List[DeliveryLog]:
        """
        Fetches all delivery log changes since the last check time.
        """
        query = text(f"SELECT * FROM {self.LOG_TABLE_NAME} WHERE LOGDATE > :last_check")

        with self._engine.connect() as conn:
            result = conn.execute(query, {"last_check": last_check_time})
            rows = result.fetchall()
            row_dicts = [
                {k.lower(): v for k, v in row._mapping.items()} for row in rows
            ]
           
            valid_logs = []
            for row_dict in row_dicts:
                try:
                    # Try to validate the row
                    log = DeliveryLog.model_validate(row_dict)
                    valid_logs.append(log)
                except ValidationError:
                    # If validation fails, skip this row and continue.
                    # It is highly recommended to log this failure so you know data is missing.
                    self.logger.exception(
                        "Entrega possui formatação inválida! Prosseguindo..."
                    )
                    continue
                    
            return valid_logs

    def fetch_recent_changes_by_id(self, last_id: int) -> List[DeliveryLog]:
        """
        Fetches all delivery log changes since the last check time.
        """
        query = text(f"SELECT * FROM {self.LOG_TABLE_NAME} WHERE ID > :last_id")

        with self._engine.connect() as conn:
            result = conn.execute(query, {"last_id": last_id})
            rows = result.fetchall()
            row_dicts = [
                {k.lower(): v for k, v in row._mapping.items()} for row in rows
            ]

            valid_logs = []
            for row_dict in row_dicts:
                try:
                    # Try to validate the row
                    log = DeliveryLog.model_validate(row_dict)
                    valid_logs.append(log)
                except ValidationError:
                    # If validation fails, skip this row and continue.
                    # It is highly recommended to log this failure so you know data is missing.
                    self.logger.exception(
                        "Entrega possui formatação inválida! Prosseguindo..."
                    )
                    continue
                    
            return valid_logs

    def fetch_deliverymen(self) -> List[FarmaxDeliveryman]:
        """
        Fetches all active deliverymen.
        """
        query = text(
            "SELECT CD_VENDEDOR, NOME FROM VENDEDORES "
            "WHERE TIPO_FUNCIONARIO = 'E' "
            "ORDER BY NOME"
        )

        with self._engine.connect() as conn:
            result = conn.execute(query)
            rows = result.fetchall()

            deliverymen = []
            for row in rows:
                # Manually create a dictionary.
                data_dict = {"cd_vendedor": row[0], "nome": row[1]}
                deliverymen.append(FarmaxDeliveryman.model_validate(data_dict))
            return deliverymen
