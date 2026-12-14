"""Run with PYTHONPATH=src: python -m reconciliation_upgrade plan|apply ..."""
import argparse
import asyncio
import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import httpx
from filelock import FileLock

from api.import_delivery import ImportDelivery
from api.integration_history import IntegrationHistory
from services.integration_recovery import RecoveryStore
from services.legacy_upgrade import LegacyUpgrade, plan


def backup(source, destination):
    if Path(destination).exists():
        raise ValueError("Backup destination already exists")
    with sqlite3.connect(source) as original:
        with sqlite3.connect(destination) as copy:
            original.backup(copy)


async def run(args):
    with FileLock(args.db + ".recovery.lock", timeout=0):
        if args.backup:
            backup(args.db, args.backup)
        store = RecoveryStore(args.db, args.merchant, args.source, args.branch)
        if args.command == "plan" and not args.server:
            return plan(store, args.migration_id)
        token = os.environ.get(args.token_env)
        if not token:
            raise ValueError("Authentication token environment variable is missing")
        async with httpx.AsyncClient(headers={
            "Authorization": token, "X-Merchant-ID": args.merchant,
        }) as http:
            client = SimpleNamespace(
                _client=http, _api_config=SimpleNamespace(velide_server=args.server)
            )
            source = IntegrationHistory(client, args.merchant)
            if args.command == "plan":
                result = plan(store, args.migration_id)
                head = await source.reconciliation_changes(None, None, 1)
                result["installationId"] = head["archiveInstallationId"]
                result["observedSnapshotSequence"] = head["snapshotSequence"]
                return result
            manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
            applied = await LegacyUpgrade(
                store, source, ImportDelivery(client, store)
            ).apply(manifest)
            return {"migrationId": manifest["migrationId"], "applied": applied}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "apply"))
    parser.add_argument("--db", required=True)
    parser.add_argument("--merchant", required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument("--branch", required=True)
    parser.add_argument("--server")
    parser.add_argument("--token-env", default="VELIDE_TOKEN")
    parser.add_argument("--migration-id")
    parser.add_argument("--manifest")
    parser.add_argument("--backup")
    parser.add_argument("--output")
    args = parser.parse_args()
    if args.command == "apply" and (not args.manifest or not args.server):
        parser.error("apply requires --manifest and --server")
    if args.command == "plan" and not args.migration_id:
        parser.error("plan requires --migration-id")
    result = json.dumps(asyncio.run(run(args)), ensure_ascii=False, indent=2)
    if args.output:
        Path(args.output).write_text(result + "\n", encoding="utf-8")
    else:
        print(result)


if __name__ == "__main__":
    main()
