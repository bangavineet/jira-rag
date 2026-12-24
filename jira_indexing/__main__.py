"""Initialize and run the local pgvector indexer."""

import argparse
import json
from pathlib import Path
import re
import sys

import psycopg

from .pipeline import Settings, index, initialize


def main() -> int:
    parser = argparse.ArgumentParser(description="Index redacted Jira text with local embeddings and PostgreSQL")
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--profile-file", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init-db", help="create the indexing schema after pgvector is installed")
    run = commands.add_parser("run", help="index new or changed redacted passages")
    run.add_argument("--limit", type=int, default=1000, help="maximum passages to process")
    run.add_argument("--issue", help="limit this run to a Jira issue key")
    args = parser.parse_args()
    try:
        settings = Settings.load(args.env_file, args.profile_file)
        if args.command == "init-db":
            initialize(settings)
            result = {"database_schema": "jira_index"}
        else:
            if not 1 <= args.limit <= 50000:
                raise ValueError("--limit must be between 1 and 50000")
            key = args.issue.upper() if args.issue else None
            if key and not re.fullmatch(r"[A-Z][A-Z0-9_]*-[0-9]+", key):
                raise ValueError("Provide a Jira issue key such as PAY-241")
            result = index(settings, args.limit, key)
    except (psycopg.errors.UndefinedTable, psycopg.errors.InvalidSchemaName):
        print("Initialize the Jira extraction and indexing schemas first", file=sys.stderr)
        return 1
    except psycopg.Error as error:
        print(f"PostgreSQL operation failed ({type(error).__name__})", file=sys.stderr)
        return 1
    except (ImportError, OSError, RuntimeError, ValueError) as error:
        detail = str(error) if isinstance(error, ValueError) else type(error).__name__
        print(f"Indexing failed: {detail}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
