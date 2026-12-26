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

# --- planned (appear with their milestone; see docs/spec.md §5) ---
# run:    uv run skynet_agents                        — M1
# mock:   mock Skynet API + OpenAI-compatible mock router — M1/M2
# smoke:  harness in bwrap -> proxy -> egress -> mocks — M2
# probe:  live probe of the Skynet agent API in the owner's test chat — M1

# --- cleanup ---

# Local runtime state only (data/ is gitignored); never touches git history
clean:
    rm -rf data .pytest_cache .ruff_cache && find . -name __pycache__ -type d -prune -not -path './.venv/*' -exec rm -rf {} +
