"""The secrets check before any memory commit (AGENTS.md §0, ADR 0008, docs/spec.md §4.10): the
agent writes its memory itself, and nothing from the allowed paths goes to GitHub until every
changed file passes. Two nets: the exact values of the secrets the навес itself holds, and a
deny-list of token shapes. A finding names the file, the line and the pattern — never the value."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .config import Settings

MAX_FILE_BYTES = 1024 * 1024  # memory files are text and small
MIN_KNOWN_LEN = 8  # a shorter "secret" would match ordinary words
_DOC_EXT = (".md", ".txt", ".pdf", ".json", ".docx", ".xlsx", ".csv", ".png", ".jpg")


@dataclass(frozen=True)
class Finding:
    kind: str  # secret | binary | too_large
    pattern: str  # a pattern name, or the env name of a known secret; "" for binary/too_large
    path: str  # relative to the repository root
    line: int | None = None

    def as_dict(self) -> dict[str, object]:
        return {"kind": self.kind, "pattern": self.pattern, "file": self.path, "line": self.line}


_OPAQUE = r"[A-Za-z0-9_\-.+=]{20,}"  # a token has no spaces and no slashes


def _plausible(name: str, value: str) -> bool:
    """Token shapes that also match ordinary text need a token-looking value: real keys carry
    digits; a file name or a URL segment like `sk-architecture` does not."""
    if name == "assigned_secret" and value.lower().endswith(_DOC_EXT):
        return False
    return (
        name not in ("openai_style_key", "bearer_token", "assigned_secret")
        or sum(c.isdigit() for c in value) >= 2
    )


PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("telegram_bot_token", re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{30,50}\b")),  # 35 today
    ("openai_style_key", re.compile(r"\bsk-([A-Za-z0-9_-]{15,})\b")),
    (
        "github_token",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})\b"),
    ),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    (
        "private_key_block",
        re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY"),
    ),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    ("zai_style_key", re.compile(r"\b[0-9a-f]{32}\.[A-Za-z0-9]{16}\b")),
    ("bearer_token", re.compile(r"(?i)\bbearer\s+([A-Za-z0-9_.=-]{20,})")),
    (
        "assigned_secret",
        re.compile(
            r"(?iu)\b(?:api[_-]?key|apikey|secret|password|passwd|token|пароль|секрет|токен|ключ)"
            r"\b\s*[:=]\s*[\"']?(" + _OPAQUE + r")"
        ),
    ),
)


def known_secrets(settings: Settings) -> list[tuple[str, str]]:
    """(env name, value) of what the навес holds — the first thing an agent might paste."""
    out = []
    for name, value in (
        ("AGENTS_AUTH_TOKEN", settings.agents_auth_token),
        ("LLM_API_KEY", settings.llm_api_key),
        ("GITHUB_TOKEN", settings.github_token),
    ):
        if value and len(value) >= MIN_KNOWN_LEN:
            out.append((name, value))
    return out


def scan_text(text: str, rel: str, known: list[tuple[str, str]]) -> Finding | None:
    for name, value in known:
        idx = text.find(value)
        if idx >= 0:
            return Finding("secret", f"known:{name}", rel, text.count("\n", 0, idx) + 1)
    for name, rx in PATTERNS:
        for m in rx.finditer(text):
            if m.lastindex and not _plausible(name, m.group(1)):
                continue
            return Finding("secret", name, rel, text.count("\n", 0, m.start()) + 1)
    return None


def is_binary(head: bytes) -> bool:
    return b"\0" in head[:8192]


def scan_file(
    path: Path, rel: str, known: list[tuple[str, str]], *, max_bytes: int = MAX_FILE_BYTES
) -> Finding | None:
    """One changed file on its way to GitHub: too large, binary, or carrying a secret."""
    try:
        size = path.stat().st_size
    except OSError:
        return Finding("missing", "", rel)
    if size > max_bytes:
        return Finding("too_large", "", rel)
    try:
        data = path.read_bytes()
    except OSError:
        return Finding("missing", "", rel)
    if is_binary(data):
        return Finding("binary", "", rel)
    return scan_text(data.decode("utf-8", "replace"), rel, known)
