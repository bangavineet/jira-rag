"""Run a hybrid Jira search from PowerShell."""

import argparse
import json
from pathlib import Path
import sys

import psycopg

from .service import Settings, search


def main() -> int:
    parser = argparse.ArgumentParser(description="Search the local Jira index using pgvector and PostgreSQL keywords")
    parser.add_argument("query", help="search text or a Jira key")
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--profile-file", type=Path)
    parser.add_argument("--project", action="append", default=[], help="filter by Jira project key")
    parser.add_argument("--issue-type", action="append", default=[], help="filter by Jira issue type")
    parser.add_argument("--issue-key", action="append", default=[], help="restrict results to a Jira issue")
    parser.add_argument("--limit", type=int, help="maximum Jira issues to return")
    parser.add_argument("--json", action="store_true", help="return JSON instead of a console report")
    args = parser.parse_args()
    try:
        settings = Settings.load(args.env_file, args.profile_file)
        result = search(
            settings, args.query, projects=tuple(args.project), issue_types=tuple(args.issue_type),
            issue_keys=tuple(args.issue_key), limit=args.limit,
        )
    except (psycopg.errors.UndefinedTable, psycopg.errors.InvalidSchemaName, psycopg.errors.UndefinedColumn):
        print("Initialize or refresh the search view with jira_indexing init-db", file=sys.stderr)
        return 1
    except psycopg.Error as error:
        print(f"PostgreSQL search failed ({type(error).__name__})", file=sys.stderr)
        return 1
    except (ImportError, OSError, RuntimeError, ValueError) as error:
        detail = str(error) if isinstance(error, ValueError) else type(error).__name__
        print(f"Search failed: {detail}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, indent=2))
    elif not result["issues"]:
        print(f"No results in collection {result['profile']}.")
    else:
        for index, issue in enumerate(result["issues"], 1):
            print(f"{index}. {issue['jira_key']} ({issue['project']}, {issue['issue_type']})")
            if issue["jira_url"]:
                print(f"   {issue['jira_url']}")
            for ref in issue["references"]:
                print(f"   [{ref['source_type']} {ref['source_id']}] {ref['locator']}")
                print(f"   {ref['excerpt']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
