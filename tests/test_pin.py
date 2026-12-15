"""Phone PIN hashing. Only obviously fake PINs."""
import pytest

from switchboard_sdk.auth.pin import hash_pin, valid_pin, verify_pin

FAKE_PIN = "4826"
FAST = 1000


def test_hash_format_and_round_trip():
    hashed = hash_pin(FAKE_PIN, iterations=FAST)
    scheme, iterations, salt, digest = hashed.split("$")
    assert scheme == "pbkdf2_sha256"
    assert iterations == str(FAST)
    assert len(bytes.fromhex(salt)) >= 16
    assert len(bytes.fromhex(digest)) == 32
    assert verify_pin(hashed, FAKE_PIN)
    assert not verify_pin(hashed, "2773")


def test_default_iterations_are_200k():
    assert hash_pin(FAKE_PIN).split("$")[1] == "200000"


def test_salt_is_random_unless_given():
    assert hash_pin(FAKE_PIN, iterations=FAST) != hash_pin(FAKE_PIN, iterations=FAST)
    salt = bytes(range(16))
    assert hash_pin(FAKE_PIN, iterations=FAST, salt=salt) == hash_pin(FAKE_PIN, iterations=FAST, salt=salt)
    assert hash_pin(FAKE_PIN, iterations=FAST, salt=salt).split("$")[2] == salt.hex()


def test_known_vector():
    import hashlib

    salt = b"fake-salt-000001"
    want = hashlib.pbkdf2_hmac("sha256", b"4826", salt, FAST).hex()
    assert hash_pin(FAKE_PIN, iterations=FAST, salt=salt) == f"pbkdf2_sha256${FAST}${salt.hex()}${want}"


@pytest.mark.parametrize("pin", ["", "123", "123456789", "12a4", "١٢٣٤", " 4826", None, 4826])
def test_hash_pin_refuses_anything_but_4_to_8_ascii_digits(pin):
    with pytest.raises(ValueError) as excinfo:
        hash_pin(pin, iterations=FAST)
    if pin:
        assert str(pin) not in str(excinfo.value)
    assert not valid_pin(pin)


@pytest.mark.parametrize("pin", ["0000", "4826", "12345678"])
def test_valid_pin(pin):
    assert valid_pin(pin)


@pytest.mark.parametrize("candidate", ["", "482", "48266", "4826 ", "482a", "٤٨٢٦", None, 4826, "2" * 500])
def test_verify_rejects_wrong_and_non_digit_candidates(candidate):
    assert verify_pin(hash_pin(FAKE_PIN, iterations=FAST), candidate) is False


@pytest.mark.parametrize("bad", [
    "", "4826", "pbkdf2_sha256", "pbkdf2_sha256$1000$zz$zz", "pbkdf2_sha256$x$00$00", "pbkdf2_sha256$0$00$00",
    "pbkdf2_sha256$-5$00$00", "pbkdf2_sha256$1000$$", "md5$1000$00$00", "pbkdf2_sha256$1000$00$00$00",
    "pbkdf2_sha256$999999999999$00$00", None, 5, b"pbkdf2_sha256$1000$00$00",
])
def test_verify_with_malformed_hash_is_false_and_never_raises(bad):
    assert verify_pin(bad, FAKE_PIN) is False


def test_the_pin_module_stays_standard_library_only_and_python_310_compatible():
    import ast
    from pathlib import Path

    import switchboard_sdk.auth.pin

    for module in (switchboard_sdk.auth.pin,):
        source = Path(module.__file__).read_text(encoding="utf-8")
        assert "from __future__ import annotations" in source
        ast.parse(source, feature_version=(3, 10))
