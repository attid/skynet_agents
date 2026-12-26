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

# --- planned (appear with their milestone; see docs/spec.md §5) ---
# mock-router: OpenAI-compatible mock LLM router — M2
# smoke:  harness in bwrap -> proxy -> egress -> mocks — M2
# build:  docker image — M5

# --- cleanup ---

# Local runtime state only (data/ is gitignored); never touches git history
clean:
    rm -rf data .pytest_cache .ruff_cache && find . -name __pycache__ -type d -prune -not -path './.venv/*' -exec rm -rf {} +
