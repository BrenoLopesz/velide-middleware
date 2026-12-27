"""Offline, one-reference diagnosis. No schema setup, token reads or sync workers."""
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3

import fdb
import pytz

from backend_profiles import absolute, configurations
from connectors.farmax.intake_window import intake_timestamp, local_cutoff
from utils.source_identity import configured_scope, configured_source_identity, configured_source_timezone


def _readonly(path):
    return closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=2))


def _current_timestamp(snapshot):
    branches, deliveries, items = (snapshot[k] for k in ("filiais_locais", "entregas_ate_duas", "itens"))
    if len(branches) != 1 or branches[0] is None or len(deliveries) != 1 or not items:
        return None
    delivery = deliveries[0]
    if delivery["filial"] != branches[0] or any(item["filial"] != branches[0] for item in items):
        return None
    clocks = {(item["data_caixa"], item["hora"]) for item in items}
    if len(clocks) != 1 or not delivery["data"]:
        return None
    day, clock = clocks.pop()
    return intake_timestamp(delivery["data"], day, clock) if day and clock else None


def _window(db, profile, receipt, current, tracked):
    """Describe the date filter, not eligibility, dispatch or delivery."""
    zone = configured_source_timezone(profile)
    cutoff = None
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='UpgradeInstallation'").fetchone():
        record = db.execute("""SELECT adopted_at,source_timezone FROM UpgradeInstallation u
            JOIN SyncScope s ON s.id=u.id AND s.scope=u.scope WHERE u.id=1 AND u.scope=?""",
                            (configured_scope(profile),)).fetchone()
        if record and record[0] and zone and record[1] == zone:
            try:
                cutoff = local_cutoff(record[0], pytz.timezone(zone))
            except (TypeError, ValueError, OverflowError, pytz.UnknownTimeZoneError):
                pass
    recorded = None
    if receipt and receipt["resolvido"]:
        try:
            # Only return the parsed clock, never arbitrary source data.
            recorded = datetime.fromisoformat(json.loads(receipt["payload"])["before_intake"])
        except (KeyError, TypeError, ValueError):
            pass
    if tracked:
        reason = "Há registro de pedido, vínculo ou conexão responsável. Confira o histórico antes de reenviar."
    elif recorded:
        reason = "Exclusão registrada: venda anterior ao início da integração. Confira o histórico antes de reenviar."
    elif cutoff is None or current is None:
        reason = "Não foi possível confirmar a janela de entrada. Confira a instalação, a filial e os dados da venda."
    elif current < cutoff:
        reason = "Pelos dados atuais, a venda é anterior ao início da integração. Motivo original não registrado."
    else:
        reason = "Os dados atuais estão dentro da janela de entrada. Isso não confirma o envio."
    return {"fuso": zone, "inicio_local": cutoff, "data_hora_atual_da_venda": current,
            "venda_excluida_por_data": recorded, "orientacao": reason}


def _journal(profile, key, identity, current, owner):
    scope = configured_scope(profile)
    with _readonly(profile.sqlite_path) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM SyncScope WHERE id=1 AND scope=? AND source_identity=?",
                          (scope, identity)).fetchone():
            raise ValueError("Origem local não confirmada.")
        receipt = db.execute("""SELECT payload, resolved AS resolvido, attempts AS tentativas,
            CASE WHEN resolved=0 AND retry_at>0 THEN datetime(retry_at,'unixepoch') END AS nova_consulta_utc,
            COALESCE(last_error='Unknown sale item status',0) AS situacao_desconhecida_rc5
            FROM SyncSource WHERE scope=? AND source_id=?""", (scope, "farmax:" + key)).fetchone()
        order = db.execute("""SELECT submission AS envio, cancellation AS cancelamento,
            attempts AS tentativas, external_id IS NOT NULL AS vinculado, job_id IS NOT NULL AS processamento,
            source_review IS NOT NULL AS revisao FROM SyncOrders WHERE scope=? AND internal_id=?""",
                           (scope, key)).fetchone()
        order = dict(order) if order else None
        decisions = []
        if "dispatch_state" in {col[1] for col in db.execute("PRAGMA table_info(SyncOrders)")}:
            if order:
                order.update(db.execute("""SELECT dispatch_state AS despacho, dispatch_started_at AS inicio_envio_utc,
                    presale_observed AS pre_venda_observada FROM SyncOrders WHERE scope=? AND internal_id=?""",
                    (scope, key)).fetchone())
            decisions = [dict(row) for row in db.execute("""SELECT decision AS decisao, observed_at AS observada_utc, evidence
                FROM SyncFarmaxDecisions WHERE scope=? AND internal_id=? ORDER BY sequence DESC LIMIT 3""",
                (scope, key))]
            for item in decisions:
                evidence = json.loads(item.pop("evidence"))
                if evidence.get("outcome"):
                    item["resultado"] = evidence["outcome"]
        mapped = db.execute("SELECT 1 FROM DeliveryMapping WHERE internal_delivery_id=?", (key,)).fetchone()
        observations = []
        for row in db.execute("""SELECT evidence FROM SyncFarmaxEvents WHERE scope=? AND internal_id=?
                ORDER BY sequence DESC LIMIT 3""", (scope, key)):
            event = json.loads(row[0])
            observations.append(dict(aceita=event.get("accepted"), decisao=event.get("decision"),
                                     itens=event.get("total_items"), pre_venda_cancelada=bool(event.get("presale_void")),
                                     situacoes=sorted({entry["status"] for entry in event.get("ledger", [])})))
        window = _window(db, profile, receipt, current, bool(owner or mapped or order))
        source = dict(receipt) if receipt else None
        if source:
            del source["payload"]
        return {"origem": source, "pedido": order, "janela_entrada": window,
                "mapeado": bool(mapped), "ultimas_leituras": observations, "ultimas_decisoes": decisions}


def _farmax(source, sale):
    with closing(fdb.connect(host=source.host, database=source.file, user=source.user,
                             password=source.password)) as db:
        db.begin(tpb=bytes([fdb.isc_tpb_version3, fdb.isc_tpb_read, fdb.isc_tpb_nowait, fdb.isc_tpb_concurrency]))
        try:
            cursor = db.cursor()
            cursor.execute("SELECT FIRST 2 CD_FILIAL FROM PARAMETROS")
            branches = [row[0] for row in cursor.fetchall()]
            cursor.execute("""SELECT FIRST 2 CD_FILIAL, STATUS, DATA, HORA_SAIDA, HORA_CHEGADA
                FROM ENTREGAS WHERE CD_VENDA=?""", (sale,))
            deliveries = [dict(filial=row[0], status=row[1], data=row[2], com_saida=row[3] is not None,
                               com_chegada=row[4] is not None) for row in cursor.fetchall()]
            cursor.execute("""SELECT CD_FILIAL, STATUS, CONCLUIDO, ENTREGA, TIPO_VENDA, DATA_CAIXA, HORA, COUNT(*)
                FROM VENDAS WHERE CD_VENDA=? GROUP BY 1,2,3,4,5,6,7""", (sale,))
            items = [dict(filial=row[0], status=row[1], concluido=row[2], entrega=row[3], tipo_venda=row[4],
                          data_caixa=row[5], hora=row[6], quantidade_itens=row[7]) for row in cursor.fetchall()]
            return {"filiais_locais": branches, "entregas_ate_duas": deliveries, "itens": items}
        finally:
            db.rollback()


def inspect_sale(settings, root, sale):
    if settings.target_system.value != "Farmax" or not settings.farmax or settings.onboarding:
        raise ValueError("Instalação Farmax necessária.")
    key = str(sale)
    profiles = configurations(settings, root)
    ownership = settings.backend_ownership_path or (profiles[next(iter(profiles))].sqlite_path + ".ownership.db")
    identity = configured_source_identity(settings)
    with _readonly(absolute(ownership, root)) as db:
        selected, owner, registry = db.execute("""SELECT i.active, o.profile, i.identity
            FROM Installation i LEFT JOIN Owners o ON o.internal_id=? WHERE i.id=1 AND i.source=?""",
                                               (key, identity)).fetchone()
        if settings.backend_profiles and settings.backend_ownership_id != registry:
            raise ValueError("Registro de propriedade divergente.")
    snapshot = _farmax(settings.farmax, sale)
    current = _current_timestamp(snapshot)
    journals = {name: _journal(profile, key, identity, current, owner) for name, profile in profiles.items()}
    return {"venda": key, "entrada": selected, "proprietario": owner, "conexoes": journals,
            "farmax": snapshot}
