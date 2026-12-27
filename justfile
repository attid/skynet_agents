# skynet_agents — operational commands. `just <recipe>`; `just` alone lists them.
# Everything runs through uv; nothing here pushes, tags, or touches the network unless the recipe says so.

default:
    @just --list

# --- development ---

# Install deps (uv). The harness tool and bubblewrap checks come with the sandbox milestone (M2).
setup:
    uv sync --group dev

fmt:
    uv run --group dev ruff format skynet_agents tests scripts

lint:
    uv run --group dev ruff check skynet_agents tests scripts

test:
    uv run --group dev pytest -q

# lint + test
check: lint test

# --- runtime (M1) ---

# Run the навес locally on LISTEN_API (.env: AGENTS_AUTH_TOKEN, SKYNET_API_URL, ...)
run:
    uv run python -m skynet_agents

# Live probe of the Skynet agents API in the owner's test chat (owner's command only; nothing without --chat-id)
probe agent *args:
    uv run python scripts/probe_skynet.py {{agent}} {{args}}

# Mock Skynet as a process (the agents API of the contract on a real port; see scripts/mock_skynet.py --help)
mock *args:
    uv run python scripts/mock_skynet.py {{args}}

# End to end: the real навес process against the mock Skynet process (intake, answers, retries, shutdown)
smoke:
    uv run --group dev pytest -q -m e2e tests/test_e2e.py

# The real bubble on this host: the probe in bwrap -> forwarder -> LLM proxy -> mock router; egress
# denies loopback; the whole навес answers with the probe's report. Needs bwrap (fail-closed otherwise).
smoke-sandbox:
    @command -v bwrap >/dev/null || { echo "bwrap (bubblewrap) is not installed: no run without isolation" >&2; exit 2; }
    uv run --group dev pytest -q -m sandbox tests/test_sandbox_smoke.py

# The real pi in the real bubble: answer through the proxy, a message through the tools bridge,
# a session that continues, the whole навес. Needs bwrap and a pi install (PI_PACKAGE_DIR).
smoke-pi:
    @command -v bwrap >/dev/null || { echo "bwrap (bubblewrap) is not installed: no run without isolation" >&2; exit 2; }
    @uv run --group dev python -c "import shutil; from skynet_agents.config import discover_pi_package_dir; import sys; sys.exit(0 if shutil.which('node') and discover_pi_package_dir() else 1)" || { echo "pi is not installed (PI_PACKAGE_DIR or ~/.pi/agent/install)" >&2; exit 2; }
    uv run --group dev pytest -q -m pi tests/test_sandbox_smoke.py

# Mock OpenAI-compatible router as a process (for manual runs against the LLM proxy)
mock-router *args:
    uv run python scripts/mock_upstream.py {{args}}

# Deployment check: the bubble as the навес builds it, with python, node and pi inside (exit 0 = bwrap-ok)
bwrap-ok:
    uv run python -m skynet_agents bwrap-ok

# Build the runtime image locally (the same Dockerfile CI publishes to ghcr.io)
build *args:
    docker build {{args}} -t ghcr.io/attid/skynet_agents:dev .

# An agent locally, without the навес: same AGENTS.md and memory, your own pi model (docs/spec.md §4.15)
local *args:
    uv run python scripts/run_local.py {{args}}

# --- cleanup ---

# Local runtime state only (data/ is gitignored); never touches git history
clean:
    rm -rf data .pytest_cache .ruff_cache && find . -name __pycache__ -type d -prune -not -path './.venv/*' -exec rm -rf {} +
