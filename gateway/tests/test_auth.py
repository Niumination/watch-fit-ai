"""Auth: token sesi HMAC — kedaluwarsa, pemalsuan, dan secret default."""
import time

from app import auth


def test_issue_and_verify_roundtrip():
    tok = auth.issue_session_token("dev-A")
    assert auth.device_from_token(tok) == "dev-A"


def test_expired_token_is_rejected():
    tok = auth.issue_session_token("dev-A", ttl=-1)
    assert auth.device_from_token(tok) is None


def test_forged_signature_is_rejected():
    tok = auth.issue_session_token("dev-A")
    device, exp, sig = tok.split(".")
    forged = f"{device}.{exp}.{'0' * len(sig)}"
    assert auth.device_from_token(forged) is None


def test_token_for_other_device_cannot_be_reused():
    tok = auth.issue_session_token("dev-A")
    _, exp, sig = tok.split(".")
    assert auth.device_from_token(f"dev-B.{exp}.{sig}") is None


def test_expiry_is_enforced_with_fresh_timestamp():
    tok = auth.issue_session_token("dev-A", ttl=1)
    assert auth.device_from_token(tok) == "dev-A"
    time.sleep(1.1)
    assert auth.device_from_token(tok) is None


def test_default_secret_is_detectable():
    # conftest menyetel GATEWAY_SECRET=test, jadi ini tidak boleh dianggap default.
    assert auth.using_default_secret() is False


def test_device_token_env_is_registered():
    # conftest: DEVICE_TOKENS=test-dev:rahasia
    assert auth.verify_device("test-dev", "rahasia") is True
    assert auth.verify_device("test-dev", "salah") is False
    assert auth.verify_device("device-lain", "rahasia") is False
