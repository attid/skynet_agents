"""The secrets check: every pattern fires on a planted token, nothing fires on ordinary memory
text, a known secret is caught by value, binaries and oversized files are refused — and a finding
never carries the value itself."""

from __future__ import annotations

from pathlib import Path

from skynet_agents.config import Settings
from skynet_agents.secrets_check import Finding, known_secrets, scan_file, scan_text

CASES = [
    ("telegram_bot_token", "бот группы: 1234567890:AAEfarewqasdfvcxzgfdsqwerthgfdkjhyuiopq"),
    ("openai_style_key", "ключ: sk-abcdefghijklmnop0123456789"),
    ("openai_style_key", "sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_abcd"),
    ("github_token", "ghp_" + "A1b2C3d4" * 4 + "EfgH"),  # 36 chars after the prefix
    ("github_token", "github_pat_" + "A1b2C3d4E5f6" * 3),
    ("aws_access_key", "AKIA" + "QWERTYUIOPASDFGH"),
    ("google_api_key", "AIza" + "A1" * 17 + "Z"),  # 35 chars after the prefix
    ("slack_token", "xoxb-" + "123456789012" * 2),
    ("private_key_block", "-----BEGIN OPENSSH PRIVATE KEY-----"),
    ("jwt", "eyJ" + "a" * 12 + ".eyJ" + "b" * 12 + "." + "c" * 12),
    ("zai_style_key", "роутер: 0123456789abcdef0123456789abcdef.ABCDEFGHIJKLMNOP"),
    ("bearer_token", "Authorization: Bearer " + "Xy9" * 10),
    ("assigned_secret", "пароль: " + "Zx9" * 8),
    ("assigned_secret", "api_key=abcdefghijklmnopqrstuvwxyz012345"),
    ("assigned_secret", "токен = 'qweASDzxc1234567890polkmn'"),
]

CLEAN = [
    "- [2026-12-26] Отчёты по выплатам — `memory/payouts.md`",
    "токен бота: см. memory/bot.md (не записывать сюда)",
    "ключ: 2026-12-26-payouts-notes.md",
    "в слове task-1234567890123456 и disk-abcdefghij ключа нет",
    "https://example.org/a/sk-architecture-decisions — про решения",
    "диск https://example.org/very/long/path/that/looks/opaque/12345678",
    "Иван платит 5 EUR в месяц, Петр — 3.20 с 2026-11-01",
    "Bearer — это также английское слово (медведь-носильщик)",
]


def test_patterns_fire() -> None:
    for name, text in CASES:
        f = scan_text(text, "memory/x.md", [])
        assert f is not None and f.pattern == name, (name, text, f)
        assert f.line == 1 and f.kind == "secret"


def test_ordinary_text_is_clean() -> None:
    for text in CLEAN:
        assert scan_text(text, "MEMORY.md", []) is None, text


def test_line_number_and_no_value() -> None:
    text = "# Память\n\n- факт\n- токен бота 1234567890:AAEfarewqasdfvcxzgfdsqwerthgfdkjhyuiopq\n"
    f = scan_text(text, "MEMORY.md", [])
    assert f is not None and f.line == 4
    assert "AAEfarewq" not in str(f.as_dict()) and "AAEfarewq" not in repr(f)


def test_known_secret_by_value() -> None:
    s = Settings(agents_auth_token="skynet-secret-token-123", llm_api_key="k", github_token="")
    known = known_secrets(s)
    assert [n for n, _ in known] == ["AGENTS_AUTH_TOKEN"]  # short values are not "secrets"
    f = scan_text("запомнил: skynet-secret-token-123", "memory/a.md", known)
    assert f is not None and f.pattern == "known:AGENTS_AUTH_TOKEN"
    assert scan_text("обычный текст", "memory/a.md", known) is None


def test_file_scan(tmp_path: Path) -> None:
    p = tmp_path / "memory"
    p.mkdir()
    (p / "ok.md").write_text("чисто")
    assert scan_file(p / "ok.md", "memory/ok.md", []) is None
    (p / "bin.dat").write_bytes(b"\x00\x01\x02" + b"0" * 100)
    assert scan_file(p / "bin.dat", "memory/bin.dat", []) == Finding("binary", "", "memory/bin.dat")
    (p / "big.md").write_text("x" * (1024 * 1024 + 1))
    assert scan_file(p / "big.md", "memory/big.md", []) == Finding("too_large", "", "memory/big.md")
    assert scan_file(p / "nope.md", "memory/nope.md", []) == Finding(
        "missing", "", "memory/nope.md"
    )
