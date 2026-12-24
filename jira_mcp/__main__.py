"""Run the Jira evidence MCP server over stdio."""

import argparse
from contextlib import redirect_stdout
from pathlib import Path
import sys

from .server import Settings, create_server


def main() -> int:
    parser = argparse.ArgumentParser(description="Expose the indexed Jira collection to VS Code Copilot")
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--profile-file", type=Path)
    args = parser.parse_args()
    try:
        settings = Settings.load(args.env_file, args.profile_file)
        with redirect_stdout(sys.stderr):
            server = create_server(settings)
    except (OSError, ValueError) as error:
        print(f"Jira MCP configuration failed: {error}", file=sys.stderr)
        return 1
    except (ImportError, RuntimeError) as error:
        print(f"Jira MCP model startup failed ({type(error).__name__}). Check the local model and Python dependencies.", file=sys.stderr)
        return 1
    server.run(transport="stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
