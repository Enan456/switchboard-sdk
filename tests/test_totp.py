import base64

import pytest

from switchboard_sdk.auth.totp import TotpVerifier, totp_code

# RFC 6238 appendix B test secret (public, fake by definition).
RFC_SECRET = base64.b32encode(b"12345678901234567890").decode()
FAKE_SECRET = base64.b32encode(b"fake-test-secret-000").decode()
NOW = 1_700_000_010.0  # 10 s into a 30 s step


@pytest.mark.parametrize(
    ("at", "expected"),
    [(59, "94287082"), (1111111109, "07081804"), (1234567890, "89005924")],
)
def test_rfc6238_sha1_vectors(at, expected):
    assert totp_code(RFC_SECRET, at, digits=8) == expected


def test_default_is_six_digits_and_stable_within_a_step():
    code = totp_code(FAKE_SECRET, NOW)
    assert len(code) == 6 and code.isdigit()
    assert totp_code(FAKE_SECRET, NOW + 19) == code
    assert totp_code(RFC_SECRET, 59, digits=6) == "287082"


def test_secret_accepts_lowercase_spaces_and_missing_padding():
    secret = base64.b32encode(b"fake-test-secret").decode()
    assert secret.endswith("=")
    messy = secret.rstrip("=").lower()
    messy = messy[:4] + " " + messy[4:]
    assert totp_code(messy, NOW) == totp_code(secret, NOW)


def test_invalid_secret_error_does_not_leak_the_secret():
    bad = "not!base32!fake"
    with pytest.raises(ValueError) as exc:
        totp_code(bad, NOW)
    assert bad not in str(exc.value)
    assert exc.value.__cause__ is None and exc.value.__suppress_context__


def test_verify_accepts_current_step():
    assert TotpVerifier().verify("alice", FAKE_SECRET, totp_code(FAKE_SECRET, NOW), NOW)


@pytest.mark.parametrize("offset", [-30, 30])
def test_verify_accepts_one_step_either_side(offset):
    code = totp_code(FAKE_SECRET, NOW + offset)
    assert TotpVerifier().verify("alice", FAKE_SECRET, code, NOW)


@pytest.mark.parametrize("offset", [-60, 60, -90, 300])
def test_verify_rejects_outside_window(offset):
    code = totp_code(FAKE_SECRET, NOW + offset)
    assert not TotpVerifier().verify("alice", FAKE_SECRET, code, NOW)


def test_window_is_configurable():
    code = totp_code(FAKE_SECRET, NOW - 60)
    assert TotpVerifier(window=2).verify("alice", FAKE_SECRET, code, NOW)
    code = totp_code(FAKE_SECRET, NOW - 30)
    assert not TotpVerifier(window=0).verify("alice", FAKE_SECRET, code, NOW)


def test_verify_rejects_wrong_code():
    good = totp_code(FAKE_SECRET, NOW)
    wrong = f"{(int(good) + 1) % 1_000_000:06d}"
    near = {totp_code(FAKE_SECRET, NOW + o) for o in (-30, 0, 30)}
    assert wrong not in near
    assert not TotpVerifier().verify("alice", FAKE_SECRET, wrong, NOW)


@pytest.mark.parametrize(
    "code", ["", "12345", "1234567", "12a456", "abcdef", " 12345", "12345 ", "12 456", "１２３４５６", "-12345", "+12345"]
)
def test_verify_rejects_malformed_input(code):
    assert not TotpVerifier().verify("alice", FAKE_SECRET, code, NOW)


def test_verify_rejects_non_string_input():
    assert not TotpVerifier().verify("alice", FAKE_SECRET, None, NOW)  # type: ignore[arg-type]
    assert not TotpVerifier().verify("alice", FAKE_SECRET, 123456, NOW)  # type: ignore[arg-type]


def test_verify_respects_digits_setting():
    v = TotpVerifier(digits=8)
    assert v.verify("alice", RFC_SECRET, "94287082", 59)
    assert not TotpVerifier(digits=8).verify("alice", RFC_SECRET, "287082", 59)


def test_replay_same_code_twice_is_rejected():
    v = TotpVerifier()
    code = totp_code(FAKE_SECRET, NOW)
    assert v.verify("alice", FAKE_SECRET, code, NOW)
    assert not v.verify("alice", FAKE_SECRET, code, NOW)
    assert not v.verify("alice", FAKE_SECRET, code, NOW + 25)


def test_replay_older_step_after_newer_is_rejected():
    v = TotpVerifier()
    older = totp_code(FAKE_SECRET, NOW - 30)
    newer = totp_code(FAKE_SECRET, NOW)
    assert older != newer
    assert v.verify("alice", FAKE_SECRET, newer, NOW)
    assert not v.verify("alice", FAKE_SECRET, older, NOW)


def test_next_step_still_accepted_after_a_success():
    v = TotpVerifier()
    assert v.verify("alice", FAKE_SECRET, totp_code(FAKE_SECRET, NOW), NOW)
    assert v.verify("alice", FAKE_SECRET, totp_code(FAKE_SECRET, NOW + 30), NOW + 30)


def test_replay_protection_is_per_user():
    v = TotpVerifier()
    code = totp_code(FAKE_SECRET, NOW)
    assert v.verify("alice", FAKE_SECRET, code, NOW)
    assert v.verify("bob", FAKE_SECRET, code, NOW)


def test_failed_attempt_does_not_advance_replay_counter():
    v = TotpVerifier()
    assert not v.verify("alice", FAKE_SECRET, "abcdef", NOW)
    assert v.verify("alice", FAKE_SECRET, totp_code(FAKE_SECRET, NOW), NOW)
