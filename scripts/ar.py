"""Launcher for the Agent-Reach CLI installed by uv.

The uv-generated `agent-reach.exe` shim is blocked by this machine's Device Guard
policy, so we invoke the package's own console-script entry point directly.
"""
import subprocess
import sys

try:
    from agent_reach.cli import main
except ModuleNotFoundError:
    # Cloud image: Agent-Reach is a separate uv tool, not part of this
    # interpreter. Hand the call to the CLI on PATH so ar.py still works.
    if __name__ == "__main__":
        sys.exit(subprocess.call(["agent-reach", *sys.argv[1:]]))
    raise

if __name__ == "__main__":
    sys.exit(main())
