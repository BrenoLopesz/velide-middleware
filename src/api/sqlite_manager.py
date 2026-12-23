import json
import sqlite3
import logging
from typing import Optional, List, Tuple
from enum import Enum
from threading import RLock
from api.sync_schema import migrate_sync_schema
from connectors.farmax.identity import courier_key


class DeliveryStatus(Enum):
    """
    Defines the possible statuses for a delivery.
    The string value is what is stored in the database.
    """

    PENDING = "PENDENTE"
    SENDING = "ENVIANDO"
    ADDED = "ADICIONADO"
    IN_PROGRESS = "EM_ANDAMENTO"
    MISSING = "AUSENTE"
    DELIVERED = "ENTREGUE"
    FAILED = "FALHA"
    CANCELLED = "CANCELADA"
    REMOVED = "REMOVIDA"
    INDETERMINATE = "INDETERMINADO"
    RECONCILED_COMPLETED = "REALIZADO_RECONCILIADO"


class SQLiteManager:
    """
    Manages 'DeliverymenMapping' and 'DeliveryMapping' tables in a SQLite database.

    This class is designed to be used as a context manager to ensure
    that database connections are handled safely and automatically.

    Table 1 Schema:
    DeliverymenMapping (
        velide_id TEXT PRIMARY KEY NOT NULL,
        local_id  TEXT UNIQUE NOT NULL
    )

    Table 2 Schema:
    DeliveryMapping (
        external_delivery_id TEXT PRIMARY KEY NOT NULL,
        internal_delivery_id TEXT UNIQUE NOT NULL,
        status TEXT NOT NULL CHECK(
        status IN ('PENDENTE', 'EM_ANDAMENTO', 'ENTREGUE', 'FALHA', 'CANCELADA')
        )
    )
    """

    _schema_lock = RLock()

    def __init__(self, db_path: str):
        """
        Initializes the database manager.

        Args:
            db_path (str): The file path to the SQLite database.
        """
        if db_path is None:
            # This check is good, although the type hint `str` implies non-None.
            raise ValueError(
                "É necessário informar o caminho para o banco de dados SQLite."
            )

        self.logger = logging.getLogger(__name__)
        self.db_path = db_path
        self.conn: Optional[sqlite3.Connection] = None

    def __enter__(self) -> "SQLiteManager":
        # Also serialize connection-level WAL setup for concurrent first opens.
        with self._schema_lock:
            return self._open()

    def _open(self) -> "SQLiteManager":
        """
        Opens the database connection and creates the tables if they don't exist.

        This method is called when entering a 'with' statement.

        Returns:
            SQLiteManager: The current instance of the class.
        """
        try:
            self.conn = sqlite3.connect(self.db_path)
            # This tells SQLite: "When I delete rows, shrink the file immediately."
            self.conn.execute("PRAGMA auto_vacuum = 1;")

            # Enable WAL Mode
            # This allows concurrent readers and writers.
            self.conn.execute("PRAGMA journal_mode = WAL;")

            # Acknowledged queue entries must survive a host power loss as well.
            self.conn.execute("PRAGMA synchronous = FULL;")

            # Foreign Keys
            self.conn.execute("PRAGMA foreign_keys = ON;")

            self._create_tables()
            migrate_sync_schema(self.conn, self.db_path)
            return self
        except Exception as error:
            from utils.log_messages import history_failure
            self.logger.exception(
                f"Erro ao conectar ao banco de dados em {self.db_path}.",
                extra={"user_message": history_failure("open", error)}
            )
            if self.conn:
                self.conn.close()
                self.conn = None
            raise

    def __exit__(self, exc_type, exc_val, exc_tb):
        """
        Closes the database connection, committing or rolling back changes.

        - If no exception occurred (exc_type is None), changes are committed.
        - If an exception occurred, changes are rolled back.

        This method is called when exiting a 'with' statement.
        """
        if self.conn:
            try:
                if exc_type is None:
                    self.conn.commit()
                else:
                    self.logger.warning(
                        f"Desfazendo mudanças devido ao erro: {exc_val}", extra={"diagnostic_only": True}
                    )
                    self.conn.rollback()
            except sqlite3.Error:
                self.logger.exception("Erro durante saída.")
                raise
            finally:
                self.conn.close()
                self.conn = None

    def _get_conn(self) -> sqlite3.Connection:
        """
        Internal helper to retrieve the active connection.

        Raises:
            ConnectionError: If the connection is None (context manager not used).

        Returns:
            sqlite3.Connection: A valid, non-None database connection.
        """
        if self.conn is None:
            raise ConnectionError("Conexão fechada. Utilize o contexto 'with'.")
        return self.conn

    def _create_tables(self):
        """
        Internal method to create all required tables.

        Uses 'CREATE TABLE IF NOT EXISTS' to be idempotent (safe to run multiple times).
        """
        conn = self._get_conn()

        create_deliverymen_table_query = """
        CREATE TABLE IF NOT EXISTS DeliverymenMapping (
            velide_id TEXT PRIMARY KEY NOT NULL,
            local_id  TEXT UNIQUE NOT NULL
        );
        """

        # Get all valid enum status strings for the CHECK constraint
        status_values = ", ".join([f"'{s.value}'" for s in DeliveryStatus])

        create_delivery_table_query = f"""
        CREATE TABLE IF NOT EXISTS DeliveryMapping (
            external_delivery_id TEXT PRIMARY KEY NOT NULL,
            internal_delivery_id TEXT UNIQUE NOT NULL,
            status TEXT NOT NULL CHECK(status IN ({status_values})),
            deliveryman_id TEXT,
            create_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        """

        # This trigger automatically updates 'updated_at' on any row update
        create_trigger_query = """
        CREATE TRIGGER IF NOT EXISTS update_delivery_mapping_timestamp
        AFTER UPDATE ON DeliveryMapping
        FOR EACH ROW
        BEGIN
            UPDATE DeliveryMapping
            SET updated_at = CURRENT_TIMESTAMP
            WHERE external_delivery_id = OLD.external_delivery_id;
        END;
        """

        try:
            conn.execute("SAVEPOINT mapping_schema_upgrade")
            conn.execute(create_deliverymen_table_query)
            conn.execute(create_delivery_table_query)
            definition = conn.execute(
                "SELECT sql FROM sqlite_master WHERE name = 'DeliveryMapping'"
            ).fetchone()[0]
            if "'REMOVIDA'" not in definition:
                # Rebuild the old CHECK while preserving every durable identity.
                columns = [row[1] for row in conn.execute("PRAGMA table_info(DeliveryMapping)")]
                supported = {"external_delivery_id", "internal_delivery_id", "status",
                             "deliveryman_id", "create_at", "updated_at"}
                if not set(columns) <= supported:
                    raise sqlite3.DatabaseError("Unknown legacy mapping columns require reviewed migration")
                copied = ",".join(columns)
                # Some pre-journal schemas allowed NULL housekeeping timestamps.
                # Use the new table's default only for missing values.
                values = ",".join(
                    f"COALESCE({name}, CURRENT_TIMESTAMP)"
                    if name in ("create_at", "updated_at") else name
                    for name in columns
                )
                conn.execute("DROP TRIGGER IF EXISTS update_delivery_mapping_timestamp")
                conn.execute("ALTER TABLE DeliveryMapping RENAME TO DeliveryMapping_old")
                conn.execute(create_delivery_table_query)
                conn.execute(
                    "INSERT INTO DeliveryMapping (" + copied + ") SELECT " + values
                    + " FROM DeliveryMapping_old"
                )
                conn.execute("DROP TABLE DeliveryMapping_old")
                # Earlier scoped recovery persisted deletedAt but projected the
                # underlying lifecycle as active. Repair before first hydration,
                # including offline upgrades and retries at the same frontier.
                if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                "AND name='IntegrationProjection'").fetchone():
                    projections = conn.execute("SELECT delivery_id,state FROM IntegrationProjection")
                    conn.executemany(
                        "UPDATE DeliveryMapping SET status=? WHERE external_delivery_id=?",
                        ((DeliveryStatus.REMOVED.value, delivery_id)
                         for delivery_id, state in projections
                         if json.loads(state).get("deletedAt") is not None),
                    )
            conn.execute(create_trigger_query)
            conn.execute("RELEASE SAVEPOINT mapping_schema_upgrade")
        except sqlite3.Error:
            conn.execute("ROLLBACK TO SAVEPOINT mapping_schema_upgrade")
            conn.execute("RELEASE SAVEPOINT mapping_schema_upgrade")
            self.logger.exception("Falha ao criar tabelas ou trigger.", extra={"diagnostic_only": True})
            raise

    # -----------------------------------------------------------------
    # DeliverymenMapping Methods
    # -----------------------------------------------------------------

    def add_mapping(self, velide_id: str, local_id: str) -> bool:
        """
        Adds a new mapping between a velide_id and a local_id.

        Args:
            velide_id (str): The Velide ID.
            local_id (str): The Local ID.

        Returns:
            bool: True if the mapping was added successfully, False if a
                  constraint (PRIMARY KEY or UNIQUE) was violated.
        """
        conn = self._get_conn()
        insert_query = (
            "INSERT INTO DeliverymenMapping (velide_id, local_id) VALUES (?, ?)"
        )
        try:
            conn.execute(insert_query, (velide_id, local_id))
            self.logger.debug(f"Adicionado mapeamento: {velide_id} -> {local_id}")
            return True
        except sqlite3.IntegrityError as e:
            # This catches violations of PRIMARY KEY (velide_id) or
            # UNIQUE (local_id) constraints.
            self.logger.warning(
                f"Falha ao mapear ({velide_id}, {local_id}). Motivo: {e}"
            )
            return False
        except sqlite3.Error:
            self.logger.exception(
                "Ocorreu um erro inesperado ao adicionar um mapeamento."
            )
            return False

    def add_many_mappings(self, mappings: List[Tuple[str, str]]) -> int:
        """
        Updates mappings only if they have actually changed.
        
        1. Fetches current state of these IDs.
        2. Compares input vs. current state.
        3. Uses INSERT OR REPLACE only on the specific rows that differ.
        """
        conn = self._get_conn()
        if not mappings:
            self.logger.info("Nenhum entregador selecionado.")
            return 0

        try:
            cursor = conn.cursor()
            
            # 1. Get the list of IDs we are trying to update
            incoming_ids = [m[0] for m in mappings]
            
            # 2. Fetch the CURRENT state of these IDs from the DB
            # Note: If list is massive (>900 items), consider chunking this part.
            placeholders = ','.join('?' * len(incoming_ids))
            query = (
                "SELECT velide_id, local_id "
                f"FROM DeliverymenMapping WHERE velide_id IN ({placeholders})"
            )
            
            cursor.execute(query, incoming_ids)
            existing_rows = dict(cursor.fetchall())  

            # 3. Filter: Keep only New rows OR rows where values differ
            to_insert = []
            for v_id, new_local_id in mappings:
                current_local_id = existing_rows.get(v_id)
                
                # Condition: If it's new (None) OR the value is different
                if courier_key(current_local_id) != courier_key(new_local_id):
                    to_insert.append((v_id, new_local_id))

            final_mapping = dict(conn.execute("SELECT velide_id,local_id FROM DeliverymenMapping"))
            final_mapping.update(mappings)
            if (len(set(incoming_ids)) != len(incoming_ids)
                    or len({courier_key(code) for code in final_mapping.values()}) != len(final_mapping)):
                raise ValueError("Courier mappings must be explicitly one-to-one")

            # 4. If nothing changed, return 0 immediately (Save DB write)
            if not to_insert:
                self.logger.debug(
                    f"Processados {len(mappings)} mapeamentos. "
                    "Nenhum dado novo detectado."
                )
                return 0

            # Delete only explicitly edited keys, allowing an intentional swap
            # without silently stealing another courier's local identity.
            cursor.executemany("DELETE FROM DeliverymenMapping WHERE velide_id=?", [(entry[0],) for entry in to_insert])
            insert_query = (
                "INSERT INTO DeliverymenMapping (velide_id, local_id) "
                "VALUES (?, ?)"
            )
            
            cursor.executemany(insert_query, to_insert)
            
            # The count is exactly the length of our filtered list
            real_changes = len(to_insert)

            self.logger.debug(
                f"Processados {len(mappings)} mapeamentos. "
                f"{real_changes} atualizações aplicadas."
            )
            return real_changes

        except sqlite3.Error:
            self.logger.exception(
                "Ocorreu um erro inesperado durante "
                "a adição de mapeamento de entregadores."
            )
            # The __exit__ method will handle the rollback.
            raise  # Re-raise to trigger rollback in __exit__

    def get_local_id(self, velide_id: str) -> Optional[str]:
        """
        Retrieves the local_id associated with a given velide_id.

        Args:
            velide_id (str): The Velide ID to search for.

        Returns:
            Optional[str]: The corresponding local_id if found, else None.
        """
        conn = self._get_conn()
        query = "SELECT local_id FROM DeliverymenMapping WHERE velide_id = ?"
        try:
            cursor = conn.execute(query, (velide_id,))
            result = cursor.fetchone()
            return result[0] if result else None
        except sqlite3.Error:
            self.logger.exception(f"Erro ao buscar `local_id` para {velide_id}.")
            return None

    def get_velide_id(self, local_id: str) -> Optional[str]:
        """
        Retrieves the velide_id associated with a given local_id.

        Args:
            local_id (str): The Local ID to search for.

        Returns:
            Optional[str]: The corresponding velide_id if found, else None.
        """
        conn = self._get_conn()
        query = "SELECT velide_id FROM DeliverymenMapping WHERE local_id = ?"
        try:
            cursor = conn.execute(query, (local_id,))
            result = cursor.fetchone()
            return result[0] if result else None
        except sqlite3.Error as e:
            self.logger.error(f"Error ao buscar `velide_id` para {local_id}: {e}")
            return None

    def delete_mapping_by_velide_id(self, velide_id: str) -> bool:
        """
        Deletes a mapping from the table based on the velide_id.

        Args:
            velide_id (str): The Velide ID of the mapping to delete.

        Returns:
            bool: True if a row was deleted, False otherwise.
        """
        conn = self._get_conn()
        query = "DELETE FROM DeliverymenMapping WHERE velide_id = ?"
        try:
            cursor = conn.execute(query, (velide_id,))
            if cursor.rowcount > 0:
                self.logger.info(f"Mapeamento deletado para o `velide_id`: {velide_id}")
                return True
            else:
                self.logger.warning(
                    f"Nenhum mapeamento encontrado para "
                    f"deletar o velide_id: {velide_id}"
                )
                return False
        except sqlite3.Error:
            self.logger.exception(f"Erro ao deletar mapeamento de {velide_id}.")
            return False

    def get_all_mappings(self) -> List[Tuple[str, str]]:
        """
        Retrieves all mappings from the table.

        Returns:
            List[Tuple[str, str]]: A list of (velide_id, local_id) tuples.
        """
        conn = self._get_conn()
        query = "SELECT velide_id, local_id FROM DeliverymenMapping"
        try:
            cursor = conn.execute(query)
            return cursor.fetchall()
        except sqlite3.Error:
            self.logger.exception("Erro ao buscar todos os mapeamentos.")
            return []

    # -----------------------------------------------------------------
    # DeliveryMapping Methods
    # -----------------------------------------------------------------

    def add_delivery_mapping(
        self, external_id: str, internal_id: str, status: DeliveryStatus
    ) -> bool:
        """
        Adds a new delivery mapping.

        Args:
            external_id (str): The external delivery ID.
            internal_id (str): The internal delivery ID.
            status (DeliveryStatus): The initial status of the delivery.

        Returns:
            bool: True if added successfully, False on a constraint violation.
        """
        conn = self._get_conn()
        query = (
            "INSERT INTO DeliveryMapping "
            "(external_delivery_id, internal_delivery_id, status) VALUES (?, ?, ?)"
        )
        try:
            conn.execute(query, (external_id, internal_id, status.value))
            self.logger.debug(
                f"Adicionado mapeamento de entrega: {external_id} -> {internal_id} "
                f"(Status: {status.name})"
            )
            return True
        except sqlite3.IntegrityError:
            self.logger.exception(
                f"Falha ao mapear entrega ({external_id}, {internal_id})."
            )
            return False
        except sqlite3.Error:
            self.logger.exception(
                "Ocorreu um erro inesperado ao adicionar um mapeamento de entrega.", extra={"diagnostic_only": True}
            )
            raise

    def add_many_delivery_mappings(
        self, mappings: List[Tuple[str, str, DeliveryStatus]]
    ) -> int:
        """
        Adds multiple delivery mappings, ignoring duplicates.

        Uses "INSERT OR IGNORE" to skip rows that would violate
        PRIMARY KEY (external_delivery_id) 
        or UNIQUE (internal_delivery_id) constraints.

        Args:
            mappings: A list of (external_id, internal_id, status) tuples.

        Returns:
            int: The number of rows actually inserted.
        """
        conn = self._get_conn()

        if not mappings:
            self.logger.warning(
                "Nenhuma mapeamento de entrega fornecido para "
                "ser armazenado."
            )
            return 0

        # Convert Enum objects to their string values for the database
        data_to_insert = [(ext, int_id, stat.value) for ext, int_id, stat in mappings]

        query = (
            "INSERT OR IGNORE INTO DeliveryMapping "
            "(external_delivery_id, internal_delivery_id, status) VALUES (?, ?, ?)"
        )
        try:
            cursor = conn.executemany(query, data_to_insert)
            inserted_count = cursor.rowcount
            self.logger.debug(
                f"Processados {len(mappings)} mapeamentos de entrega. "
                f"{inserted_count} novos inseridos."
            )
            return inserted_count
        except sqlite3.Error:
            self.logger.exception(
                "Ocorreu um erro inesperado durante o " \
                "armazenamento do mapeamento de entregas."
            )
            raise  # Re-raise to trigger rollback in __exit__

    def update_delivery_status(
        self,
        external_id: str,
        new_status: DeliveryStatus,
        deliveryman_id: Optional[str] = None,
    ) -> bool:
        """
        Updates the status of an existing delivery mapping.

        Args:
            external_id (str): The external ID of the delivery to update.
            new_status (DeliveryStatus): The new status to set.
            deliveryman_id (str): Deliveryman internal ID related to this delivery.

        Returns:
            bool: True if a row was updated, False if no matching row was found.
        """
        conn = self._get_conn()

        # We update both Status and Deliveryman ID
        query = (
            "UPDATE DeliveryMapping SET status = ?, deliveryman_id = ? "
            "WHERE external_delivery_id = ?"
        )

        try:
            # Note: If deliveryman_id is None, it saves NULL in the DB, which is correct
            # (e.g. if status changes back to PENDING, deliveryman should be cleared).
            cursor = conn.execute(
                query, (new_status.value, deliveryman_id, external_id)
            )

            if cursor.rowcount > 0:
                if not deliveryman_id:
                    self.logger.debug(
                        f"Entrega {external_id} atualizada: {new_status.name}"
                    )
                else:
                    self.logger.debug(
                        f"Entrega {external_id} atualizada: {new_status.name} "
                        f"(Entregador: {deliveryman_id})"
                    )
                return True
            else:
                self.logger.warning(
                    f"Nenhuma entrega encontrada para atualizar (ID: {external_id})", extra={"diagnostic_only": True}
                )
                return False
        except sqlite3.Error:
            self.logger.exception(
                f"Erro ao atualizar status da entrega {external_id}.", extra={"diagnostic_only": True}
            )
            raise

    def get_delivery_by_external_id(
        self, external_id: str
    ) -> Optional[Tuple[str, DeliveryStatus]]:
        """
        Retrieves a delivery's internal ID and status using its external ID.

        Args:
            external_id (str): The external delivery ID to search for.

        Returns:
            Optional[Tuple[str, DeliveryStatus]]: A tuple of
            (internal_delivery_id, status) if found, else None.
        """
        conn = self._get_conn()
        query = (
            "SELECT internal_delivery_id, status "
            "FROM DeliveryMapping WHERE external_delivery_id = ?"
        )
        try:
            cursor = conn.execute(query, (external_id,))
            result = cursor.fetchone()
            if result:
                # Convert the status string back to a DeliveryStatus enum object
                return (result[0], DeliveryStatus(result[1]))
            return None
        except sqlite3.Error:
            self.logger.exception(
                f"Erro ao buscar entrega com o ID externo {external_id}."
            )
            return None
        except ValueError:  # Catch errors if status in DB is not in Enum
            self.logger.exception(
                f"Status inválido no banco de dados para a entrega {external_id}."
            )
            return None

    def get_delivery_by_internal_id(
        self, internal_id: str
    ) -> Optional[Tuple[str, DeliveryStatus]]:
        """
        Retrieves a delivery's external ID and status using its internal ID.

        Args:
            internal_id (str): The internal delivery ID to search for.

        Returns:
            Optional[Tuple[str, DeliveryStatus]]: A tuple of
            (external_delivery_id, status) if found, else None.
        """
        conn = self._get_conn()
        query = (
            "SELECT external_delivery_id, status "
            "FROM DeliveryMapping WHERE internal_delivery_id = ?"
        )
        try:
            cursor = conn.execute(query, (internal_id,))
            result = cursor.fetchone()
            if result:
                # Convert the status string back to a DeliveryStatus enum object
                return (result[0], DeliveryStatus(result[1]))
            return None
        except sqlite3.Error:
            self.logger.exception(
                f"Erro ao buscar entrega com o ID interno {internal_id}."
            )
            return None
        except ValueError:  # Catch errors if status in DB is not in Enum
            self.logger.exception(f"Status inválido no DB para entrega {internal_id}.")
            return None

    def get_all_deliveries(self) -> List[Tuple[str, str, DeliveryStatus]]:
        """
        Retrieves all delivery mappings from the table.

        Returns:
            List[Tuple[str, str, DeliveryStatus]]: A list of
            (external_delivery_id, internal_delivery_id, status) tuples.
        """
        conn = self._get_conn()
        query = (
            "SELECT external_delivery_id, internal_delivery_id, "
            "status FROM DeliveryMapping"
        )
        try:
            cursor = conn.execute(query)
            rows = cursor.fetchall()
            # Convert all status strings to Enum objects
            return [(row[0], row[1], DeliveryStatus(row[2])) for row in rows]
        except sqlite3.Error:
            self.logger.exception("Erro ao buscar todos os mapeamentos de entrega.")
            raise
        except ValueError:
            self.logger.exception("Erro ao converter status do DB para Enum.")
            raise

    def get_active_deliveries(self) -> List[Tuple[str, str, DeliveryStatus]]:
        """
        Retrieves ONLY active deliveries (Pending, Sending, Added, In Progress).
        Excludes Terminal states (Delivered, Failed, Cancelled).
        """
        conn = self._get_conn()

        # Define terminal states
        terminal_states = (
            DeliveryStatus.DELIVERED.value,
            DeliveryStatus.FAILED.value,
            DeliveryStatus.CANCELLED.value,
            DeliveryStatus.REMOVED.value,
            DeliveryStatus.MISSING.value,
            DeliveryStatus.INDETERMINATE.value,
            DeliveryStatus.RECONCILED_COMPLETED.value,
        )

        # Create placeholders for the query (?, ?, ?)
        placeholders = ", ".join("?" for _ in terminal_states)

        query = f"""
            SELECT external_delivery_id, internal_delivery_id, status 
            FROM DeliveryMapping 
            WHERE status NOT IN ({placeholders})
        """

        try:
            cursor = conn.execute(query, terminal_states)
            rows = cursor.fetchall()
            return [(row[0], row[1], DeliveryStatus(row[2])) for row in rows]
        except sqlite3.Error:
            self.logger.exception("Erro ao buscar entregas ativas.", extra={"diagnostic_only": True})
            raise
        except ValueError:
            self.logger.exception("Erro de conversão de Enum.", extra={"diagnostic_only": True})
            raise
        
    # -----------------------------------------------------------------
    # Maintenance Methods
    # -----------------------------------------------------------------

    def prune_old_deliveries(self, days_retention: int = 90) -> int:
        # These rows are identity/deduplication tombstones, not disposable UI history.
        # A reopened delivery must reuse the same mapping, however old it is.
        return 0
