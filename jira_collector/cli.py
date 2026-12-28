"""Command line entry point for manual and scheduled collection."""

import argparse
import asyncio
from dataclasses import asdict
import json
import logging
from pathlib import Path
import sys

import httpx
import psycopg
from psycopg_pool import AsyncConnectionPool, PoolTimeout

from .client import JiraClient, JiraError
from .collector import Collector, RunResult
from .config import Settings
from .runlog import RunLog
from .storage import CollectionLocked, PostgresStorage


async def collect(settings: Settings, mode: str, issue_key: str | None = None) -> RunResult | None:
    limits = httpx.Limits(
        max_connections=settings.http_concurrency,
        max_keepalive_connections=settings.http_concurrency,
    )
    async with AsyncConnectionPool(
        settings.database_url, open=False, min_size=0, max_size=settings.db_pool_size,
        kwargs={"autocommit": True}, name="jira-ingest",
    ) as pool:
        storage = PostgresStorage(settings, pool)
        if mode == "init-db":
            await storage.initialize()
            return None
        async with httpx.AsyncClient(timeout=settings.timeout_seconds, limits=limits) as http:
            return await Collector(settings, JiraClient(settings, http), storage, RunLog(settings)).run(
                mode, issue_key=issue_key,
            )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Collect Jira REST API v2 issues into PostgreSQL")
    parser.add_argument(
        "--env-file", type=Path, default=Path(".env"),
        help="optional dotenv file; process environment variables take precedence",
    )
    parser.add_argument("--profile-file", type=Path, help="optional dotenv overrides for a named Jira collection")
    commands = parser.add_subparsers(dest="mode", required=True)
    commands.add_parser("init-db", help="create the Jira collector schema in PostgreSQL")
    commands.add_parser("backfill", help="collect the full rolling window and set the checkpoint")
    commands.add_parser("delta", help="collect updates since the last successful checkpoint")
    issue = commands.add_parser("issue", help="recollect one in-scope defect without moving the checkpoint")
    issue.add_argument("key", help="Jira issue key, for example PAY-241")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    try:
        settings = Settings.load(args.env_file, profile_file=args.profile_file, need_jira=args.mode != "init-db")
        key = args.key.upper() if args.mode == "issue" else None
        loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
        with asyncio.Runner(loop_factory=loop_factory) as runner:
            result = runner.run(collect(settings, args.mode, key))
    except (JiraError, CollectionLocked, ValueError) as error:
        logging.error("%s", error)
        return 1
    except (psycopg.errors.UndefinedTable, psycopg.errors.InvalidSchemaName, psycopg.errors.UndefinedColumn):
        logging.error("The collector schema is missing or out of date. Run init-db first.")
        return 1
    except (psycopg.Error, PoolTimeout) as error:
        logging.error("PostgreSQL operation failed (%s). Check database availability and permissions.", type(error).__name__)
        return 1
    except OSError as error:
        logging.error("Could not read or write collector files (%s)", type(error).__name__)
        return 1
    print(json.dumps(asdict(result) if result is not None else {"database_schema": "jira_ingest"}, indent=2))
    return 0
