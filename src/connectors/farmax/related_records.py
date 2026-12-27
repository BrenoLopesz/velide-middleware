"""Full sale-linked before/after snapshots, with bounded Firebird round trips."""
from collections import Counter

from sqlalchemy import text

from connectors.farmax.errors import FarmaxEvidenceError


# Header and items have stricter per-field checks. The delivery log and
# integration item versions are expected to change.
EXCLUDED = {"ENTREGAS", "VENDAS", "DELIVERYLOG", "VELIDE_ITEM_GUARD"}


class RelatedRecords(dict):
    """Keep the exact query plan for the second read in this transaction only."""

    def __init__(self, batches):
        self.batches = batches
        super().__init__((name, Counter()) for batch in batches for name, _ in batch)


def _batches(conn):
    if conn.dialect.name == "sqlite":
        rows = conn.execute(text("""SELECT t.name FROM sqlite_master t JOIN pragma_table_info(t.name) f
            WHERE t.type='table' AND upper(f.name)='CD_VENDA'"""))
        for name, in rows:
            if name.upper() not in EXCLUDED:
                yield [(name, 0)]
        return

    # Use the catalogue inside the guarded transaction. Do not cache this
    # across sales: an installation may add a payment or fiscal relation.
    rows = conn.execute(text("""SELECT TRIM(r.RDB$RELATION_NAME), COUNT(*),
            CAST(SUM(f.RDB$FIELD_LENGTH) AS INTEGER), MAX(CASE
                WHEN f.RDB$DIMENSIONS IS NOT NULL OR f.RDB$FIELD_TYPE NOT IN (7,8,10,12,13,14,16,27,35,37)
                THEN 1 ELSE 0 END)
        FROM RDB$RELATIONS r
        JOIN RDB$RELATION_FIELDS k ON k.RDB$RELATION_NAME=r.RDB$RELATION_NAME AND k.RDB$FIELD_NAME='CD_VENDA'
        JOIN RDB$RELATION_FIELDS c ON c.RDB$RELATION_NAME=r.RDB$RELATION_NAME
        JOIN RDB$FIELDS f ON f.RDB$FIELD_NAME=c.RDB$FIELD_SOURCE
        WHERE r.RDB$VIEW_BLR IS NULL AND COALESCE(r.RDB$SYSTEM_FLAG,0)=0
        GROUP BY r.RDB$RELATION_NAME ORDER BY r.RDB$RELATION_NAME"""))
    batch, width, size = [], 0, 0
    for name, columns, length, special in rows:
        if name.upper() in EXCLUDED:
            continue
        # Large, binary, array and unfamiliar fields retain the simple SELECT.
        if special or columns > 96 or length > 12000:
            yield [(name, columns)]
            continue
        if len(batch) == 8 or width + columns > 96 or size + length > 12000:
            yield batch
            batch, width, size = [], 0, 0
        batch.append((name, columns))
        width += columns
        size += length
    if batch:
        yield batch


def snapshot(conn, sale_id, before=None):
    quote = conn.dialect.identifier_preparer.quote_identifier
    result = RelatedRecords(before.batches if before is not None else list(_batches(conn)))
    for batch in result.batches:
        if len(batch) == 1:
            name = batch[0][0]
            rows = conn.execute(text("SELECT * FROM " + quote(name) + " WHERE CD_VENDA=:id"), {"id": sale_id})
            result[name].update(tuple(row) for row in rows)
            continue

        # Each relation owns disjoint result columns. UNION ALL preserves
        # duplicates; NULL padding avoids casting unrelated fields to a common
        # type, concatenating strings, or comparing lossy summaries.
        width = sum(count for _, count in batch)
        statements, slices = [], []
        offset = 0
        for pos, (name, count) in enumerate(batch):
            columns = ["NULL"] * offset + ["t.*"] + ["NULL"] * (width - offset - count)
            statements.append(f"SELECT {pos}, " + ",".join(columns) +
                              " FROM " + quote(name) + " t WHERE t.CD_VENDA=:id")
            slices.append(slice(1 + offset, 1 + offset + count))
            offset += count
        rows = conn.execute(text(" UNION ALL ".join(statements)), {"id": sale_id})
        if len(rows.keys()) != width + 1:
            raise FarmaxEvidenceError("A estrutura de tabelas vinculadas à venda mudou durante a conferência.")
        for row in rows:
            pos = row[0]
            result[batch[pos][0]][tuple(row[slices[pos]])] += 1
    return result
