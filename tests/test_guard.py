"""Tests for memd.guard secret detection and redaction."""

from memd import guard


def test_clean_prose_allowed():
    assert guard.find("The database password lives in Vault at secret/memd.") == []
    text, count = guard.redact("No credentials here.")
    assert text == "No credentials here."
    assert count == 0


def test_openai_key_variants_detected():
    samples = [
        "sk-" + "a" * 36,
        "sk-proj-" + "aB_9-cD" * 6,
        "sk-svcacct-" + "xY-1_zZ" * 6,
    ]
    for sample in samples:
        assert "openai-key" in guard.find(sample), sample
        redacted, count = guard.redact(f"key={sample}")
        assert sample not in redacted
        assert count >= 1


def test_common_secret_shapes_detected_and_redacted():
    cases = [
        ("github-token", "ghp_" + "A1b2C3d4" * 5),
        ("anthropic-key", "sk-ant-api03-" + "aB_1-cD" * 4),
        ("aws-access-key-id", "AKIAIOSFODNN7EXAMPLE"),
        ("vault-token", "hvs." + "A1b2C3d4E5f6G7h8I9j0K1l2"),
        ("private-key", "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----"),
    ]
    for kind, secret in cases:
        found = guard.find(secret)
        assert kind in found
        if kind == "anthropic-key":
            assert "openai-key" not in found
        redacted, count = guard.redact(f"prefix {secret} suffix")
        assert f"[REDACTED:{kind}]" in redacted
        assert secret not in redacted
        assert count >= 1


def test_prefixed_env_assignments_detected_and_placeholders_allowed():
    for sample in (
        "db_password=supersecret123",
        "POSTGRES_PASSWORD=supersecret123",
        "MEMD_API_TOKEN=supersecret123",
        "service_auth_token: supersecret123",
        "https://example.com/?api_key=supersecret123",
        "https://example.com/?a=1&access_token=supersecret123",
        "foo;password=supersecret123",
        "{password: supersecret123}",
    ):
        assert "password-assignment" in guard.find(sample), sample
    redacted, count = guard.redact("export POSTGRES_PASSWORD=supersecret123")
    assert redacted == "export [REDACTED:password-assignment]"
    assert count == 1
    assert guard.find("DB_PASSWORD=${DB_PASSWORD}") == []
    assert guard.find("POSTGRES_PASSWORD=<redacted>") == []
