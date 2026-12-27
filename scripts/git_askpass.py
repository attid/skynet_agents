#!/usr/bin/env python3
"""GIT_ASKPASS for skynet_agents (ADR 0008): git asks for a username and a password through this
program, and it answers from the environment of the git process — GITHUB_TOKEN never travels on
a command line, never lands in .git/config, and never reaches the sandbox. Used only when the
навес holds a token; otherwise git keeps its own credentials."""

import os
import sys


def main(argv: list[str]) -> int:
    prompt = " ".join(argv[1:]).lower()
    if "username" in prompt:
        print(os.environ.get("GIT_USER") or "x-access-token")
    else:
        print(os.environ.get("GITHUB_TOKEN", ""))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
