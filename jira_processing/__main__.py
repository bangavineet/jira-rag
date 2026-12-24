"""Prepare Jira text from the Windows VM without contacting Jira or an LLM."""

import argparse
import json
from pathlib import Path
import re
import sys

import psycopg

from .pipeline import Settings, initialize, process


def main() -> int:
    parser = argparse.ArgumentParser(description="Extract and redact Jira evidence stored in PostgreSQL")
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--profile-file", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init-db", help="create the extraction schema")
    run = commands.add_parser("run", help="process new or changed Jira records")
    run.add_argument("--limit", type=int, default=1000, help="maximum issues in this run")
    run.add_argument("--issue", help="reprocess a Jira issue key")
    args = parser.parse_args()
    try:
        settings = Settings.load(args.env_file, args.profile_file)
        if args.command == "init-db":
            initialize(settings)
            answer = {"database_schema": "jira_extract"}
        else:
            if not 1 <= args.limit <= 5000:
                raise ValueError("--limit must be between 1 and 5000")
            key = args.issue.upper() if args.issue else None
            if key and not re.fullmatch(r"[A-Z][A-Z0-9_]*-[0-9]+", key):
                raise ValueError("Provide a Jira issue key such as PAY-241")
            answer = process(settings, args.limit, key)
    except (psycopg.errors.UndefinedTable, psycopg.errors.InvalidSchemaName):
        print("The Jira ingestion and extraction schemas must be initialized", file=sys.stderr)
        return 1
    except psycopg.Error as error:
        print(f"PostgreSQL operation failed ({type(error).__name__})", file=sys.stderr)
        return 1
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 1
    print(json.dumps(answer, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
