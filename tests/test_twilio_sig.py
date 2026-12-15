"""Twilio request signatures, checked against HMACs computed here with the standard library."""
import base64
import hashlib
import hmac

from switchboard_sdk.telephony.signature import compute_signature, valid_signature

TOKEN = "fake-auth-token-for-tests"
URL = "https://voice.example.test/twilio/voice"


def _expected(token: str, signed: str) -> str:
    return base64.b64encode(hmac.new(token.encode(), signed.encode(), hashlib.sha1).digest()).decode()


def test_signature_is_hmac_sha1_base64_of_url_plus_sorted_params():
    params = {"To": "+15550100000", "CallSid": "CAfake1", "From": "+15550100001"}
    signed = URL + "CallSid" + "CAfake1" + "From" + "+15550100001" + "To" + "+15550100000"
    assert compute_signature(TOKEN, URL, params) == _expected(TOKEN, signed)


def test_parameter_order_does_not_matter_but_sorting_does():
    a = compute_signature(TOKEN, URL, {"b": "2", "a": "1"})
    b = compute_signature(TOKEN, URL, {"a": "1", "b": "2"})
    assert a == b == _expected(TOKEN, URL + "a1b2")
    assert a != _expected(TOKEN, URL + "b2a1")


def test_sorting_is_case_sensitive_like_twilio():
    # Upper-case names sort before lower-case ones (plain code-point order).
    sig = compute_signature(TOKEN, URL, {"a": "1", "B": "2"})
    assert sig == _expected(TOKEN, URL + "B2a1")


def test_no_params_signs_the_url_alone():
    assert compute_signature(TOKEN, URL, {}) == _expected(TOKEN, URL)


def test_non_ascii_values_are_utf8():
    assert compute_signature(TOKEN, URL, {"Name": "Zoë"}) == _expected(TOKEN, URL + "NameZoë")


def test_valid_signature_accepts_the_right_one():
    params = {"CallSid": "CAfake1", "From": "anonymous"}
    assert valid_signature(TOKEN, URL, params, compute_signature(TOKEN, URL, params))


def test_valid_signature_rejects_changes():
    params = {"CallSid": "CAfake1", "From": "+15550100001"}
    sig = compute_signature(TOKEN, URL, params)
    assert not valid_signature("another-fake-token", URL, params, sig)
    assert not valid_signature(TOKEN, URL + "/", params, sig)
    assert not valid_signature(TOKEN, URL, {**params, "From": "+15550100002"}, sig)
    assert not valid_signature(TOKEN, URL, {**params, "Extra": "1"}, sig)
    assert not valid_signature(TOKEN, URL, params, sig[:-2] + "AA")


def test_valid_signature_rejects_empty_and_odd_input():
    params = {"CallSid": "CAfake1"}
    assert not valid_signature(TOKEN, URL, params, "")
    assert not valid_signature(TOKEN, URL, params, "not base64 é中")
