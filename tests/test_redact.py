"""Redaction must cover tokens, keys, passwords and private keys."""
import json

from wakey.redact import redact, redact_obj


def test_hf_token() -> None:
    raw = "HF_TOKEN=hf_abcdefghijklmnopqrstuvwxyz123456"
    out = redact(raw)
    assert "abcdefghij" not in out
    assert out.startswith("HF_TOKEN=")


def test_openai_style_and_github_tokens() -> None:
    assert "abc" not in redact("key sk-proj-abcdefghijklmnop1234")
    assert "Z" * 36 not in redact("ghp_" + "Z" * 36)


def test_password_and_bearer() -> None:
    assert "hunter2" not in redact("db password=hunter2 host=x")
    assert "s3cr3t" not in redact("Authorization: Bearer s3cr3tvalue")
    assert "s3cr3t" not in redact("api_key: s3cr3tvalue")


def test_prefixed_env_secret_names() -> None:
    cases = [
        ("DB_PASSWORD=correct-horse-battery-staple", "correct-horse"),
        ("MYSQL_PWD=hunter2", "hunter2"),
        ("MY_API_KEY=abc123def456", "abc123def456"),
        ("GITHUB_TOKEN=ghp_" + "Z" * 36, "Z" * 36),
        ("PGPASSWORD=swordfish99", "swordfish99"),
    ]
    for raw, secret in cases:
        out = redact(raw)
        assert secret not in out, f"leaked in {raw!r}: {out!r}"
        assert "<redacted>" in out
    # ordinary prose must not be treated as an assignment
    assert "budget" in redact("the token budget: 100")


def test_url_credentials() -> None:
    out = redact("postgres://user:pw123@db:5432/x")
    assert "pw123" not in out


def test_private_key_block() -> None:
    text = "-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----"
    assert "MIIabc" not in redact(text)


def test_redact_obj_nested() -> None:
    data = {"env": {"HF_TOKEN": "hf_" + "a" * 30}, "list": ["password=xyz"]}
    text = json.dumps(redact_obj(data))
    assert "a" * 30 not in text
    assert "xyz" not in text
