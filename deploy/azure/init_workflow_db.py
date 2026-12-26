#!/usr/bin/env python3
"""Idempotent keyless bootstrap for FirmAware's Entra-only Azure SQL workflow DB.

Run as the Entra SQL administrator (the CI managed identity in dev/prod) to:
1. Provision the Container App managed identity as a contained Entra database
   user via `WITH SID = <client_id bytes_le>, TYPE = E` (requires zero
   Microsoft Graph / Directory Readers permissions).
2. Grant least-privilege database roles (`db_datareader`, `db_datawriter`,
   `db_ddladmin`) so the app can run workflow reads/writes without DB owner.
3. Ensure the 5 workflow tables exist (`AzureSQLStore.ensure_schema()`).
4. Idempotently seed default site recipients (`security_lead`, `site_manager`)
   for sites that have no recipients yet.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import uuid
from pathlib import Path

import pandas as pd

from firmaware.agents.store import AzureSQLStore

_SAFE_IDENT = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def client_id_to_sql_sid(client_id: str) -> str:
    """Convert a Managed Identity client ID GUID to SQL Server's 0x... varbinary SID."""
    return "0x" + uuid.UUID(client_id.strip()).bytes_le.hex().upper()


def ensure_app_db_user(
    store: AzureSQLStore,
    identity_name: str,
    client_id: str,
) -> None:
    """Idempotently create the contained Entra user and assign database roles."""
    name = identity_name.strip()
    if not _SAFE_IDENT.fullmatch(name):
        raise ValueError(f"Refusing unsafe SQL principal name: {name!r}")
    sid_hex = client_id_to_sql_sid(client_id)

    with store._connect() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT 1 FROM sys.database_principals WHERE name = ?",
            (name,),
        )
        if cur.fetchone() is None:
            cur.execute(f"CREATE USER [{name}] WITH SID = {sid_hex}, TYPE = E;")
            print(f"  created contained Entra DB user: {name} (SID={sid_hex})")
        else:
            print(f"  contained Entra DB user already exists: {name}")

        for role in ("db_datareader", "db_datawriter", "db_ddladmin"):
            cur.execute(
                """
                SELECT 1
                FROM sys.database_role_members rm
                JOIN sys.database_principals r ON rm.role_principal_id = r.principal_id
                JOIN sys.database_principals m ON rm.member_principal_id = m.principal_id
                WHERE r.name = ? AND m.name = ?
                """,
                (role, name),
            )
            if cur.fetchone() is None:
                cur.execute(f"ALTER ROLE [{role}] ADD MEMBER [{name}];")
                print(f"  granted {role} to {name}")


def collect_site_ids(csv_paths: list[Path]) -> list[str]:
    sites: set[str] = set()
    for path in csv_paths:
        if not path.is_file():
            continue
        df = pd.read_csv(path)
        if "site_id" in df.columns:
            sites.update(df["site_id"].dropna().astype(str).str.strip().tolist())
    return sorted(s for s in sites if s)


def seed_default_recipients(
    store: AzureSQLStore,
    site_ids: list[str],
    domain: str,
) -> int:
    """Seed security_lead and site_manager only for sites with no recipients yet."""
    seeded = 0
    for site_id in site_ids:
        if store.get_recipients(site_id):
            continue
        slug = site_id.lower().replace("_", "-")
        store.upsert_recipient(site_id, "security_lead", f"sec-{slug}@{domain}")
        store.upsert_recipient(site_id, "site_manager", f"mgr-{slug}@{domain}")
        seeded += 2
    return seeded


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--server",
        default=os.getenv("AZURE_WORKFLOW_SQL_SERVER_FQDN", ""),
        help="Azure SQL server FQDN (e.g. sql-firmaware-dev-fa7k.database.windows.net)",
    )
    parser.add_argument(
        "--database",
        default=os.getenv("AZURE_WORKFLOW_SQL_DB", "firmaware-workflow"),
        help="Azure SQL database name",
    )
    parser.add_argument(
        "--app-identity-name",
        default=os.getenv("FIRMAWARE_APP_IDENTITY_NAME", ""),
        help="Container App user-assigned managed identity name",
    )
    parser.add_argument(
        "--app-client-id",
        default=os.getenv("FIRMAWARE_APP_CLIENT_ID", ""),
        help="Container App user-assigned managed identity clientId (GUID)",
    )
    parser.add_argument(
        "--recipient-domain",
        default=os.getenv("FIRMAWARE_SEED_RECIPIENT_DOMAIN", "contoso.com"),
        help="Domain for idempotently seeded default site recipients",
    )
    parser.add_argument(
        "--upcoming",
        nargs="*",
        default=[
            "demo/upcoming_deployments.csv",
            "deploy/azure/fixtures/upcoming_smoke.csv",
        ],
        help="CSV paths whose site_id values should receive default recipients if empty",
    )
    args = parser.parse_args()

    if not args.server or not args.app_identity_name or not args.app_client_id:
        print(
            "init_workflow_db: --server, --app-identity-name, and --app-client-id are required",
            file=sys.stderr,
        )
        return 2

    print(f"[init-workflow-db] connecting to {args.server}/{args.database} via Entra ID")
    store = AzureSQLStore(server=args.server, database=args.database, ensure_schema=True)
    print("  ensured 5 workflow tables")

    ensure_app_db_user(store, args.app_identity_name, args.app_client_id)

    site_ids = collect_site_ids([Path(p) for p in args.upcoming])
    seeded = seed_default_recipients(store, site_ids, args.recipient_domain)
    print(f"  sites discovered: {len(site_ids)}; new default recipients seeded: {seeded}")
    print("[init-workflow-db] done")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
