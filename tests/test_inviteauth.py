"""Who an invitation is believed to come from. The From header is forgeable; only our own server's verdict counts."""
import pytest

from invitekit import ALEX, RECEIVED, SAM, SERVER, auth_results, ics, message
from switchboard_sdk.meetings.inviteauth import (
    NotAuthorised, TrustHeader, authorise, from_address, inbound_protocol, parse_authentication_results, raw_headers,
)


def check(raw, organizer=ALEX, server=SERVER, trust=None):
    return authorise(raw, organizer, authserv_id=server, trust=trust)


def refused(raw, **kw):
    with pytest.raises(NotAuthorised) as err:
        check(raw, **kw)
    return err.value.reason


def trace(*results, received=RECEIVED):
    return [("Received", received), *(("Authentication-Results", r) for r in results)]


def with_from(raw, value):
    return raw.replace(f"From: Alex Example <{ALEX}>".encode(), f"From: {value}".encode())


# ---------------------------------------------------------------- the header itself

def test_a_typical_header_is_parsed_into_server_and_results():
    server, results = parse_authentication_results(auth_results())
    assert server == SERVER
    assert [(r.method, r.result) for r in results] == [("dkim", "pass"), ("spf", "pass"), ("dmarc", "pass")]
    assert results[0].properties["header.d"] == "mail.example"
    assert results[2].properties == {"header.from": "mail.example", "policy.dmarc": "none"}


def test_comments_quotes_versions_and_case_are_handled():
    server, results = parse_authentication_results(
        'MAIL.Switchboard.Example 1 (our server; really (truly)); DKIM/1 = Pass (ok; fine) header.d="Mail.Example" ; dmarc=FAIL (p=none;)'
        ' reason="a; b = c" header.from=mail.example;')
    assert server == SERVER
    assert [(r.method, r.result) for r in results] == [("dkim", "pass"), ("dmarc", "fail")]
    assert results[0].properties == {"header.d": "mail.example"}
    assert results[1].properties == {"reason": "a; b = c", "header.from": "mail.example"}
    assert parse_authentication_results(f"{SERVER}; none") == (SERVER, ())
    assert parse_authentication_results(f"{SERVER}") == (SERVER, ())
    assert parse_authentication_results(f"{SERVER}; dkim=pass header.b=AbC= header.d=mail.example")[1][0].properties == {
        "header.b": "abc=", "header.d": "mail.example"}


def test_escaped_quotes_do_not_end_a_quoted_string():
    # one quoted value holding \" and what looks like a second result; a naive splitter would see dkim=pass
    header = f'{SERVER}; spf=pass smtp.mailfrom="a\\"; dkim=pass header.d=mail.example; x=\\"b"@evil.example; dmarc=fail header.from=mail.example'
    server, results = parse_authentication_results(header)
    assert [(r.method, r.result) for r in results] == [("spf", "pass"), ("dmarc", "fail")]
    assert results[0].properties["smtp.mailfrom"] == 'a"; dkim=pass header.d=mail.example; x="b@evil.example'


def test_a_result_hidden_in_a_comment_or_a_quoted_string_is_not_a_result():
    for decoy in ('(x; dkim=pass header.d=mail.example)', '(a (nested \\) ; dkim=pass header.d=mail.example) b)',
                  'reason="; dkim=pass header.d=mail.example"'):
        _, results = parse_authentication_results(f"{SERVER}; spf=pass {decoy} smtp.mailfrom=x; dmarc=pass header.from=mail.example")
        assert [(r.method, r.result) for r in results] == [("spf", "pass"), ("dmarc", "pass")]


@pytest.mark.parametrize("header", [
    "", ";", '"', f'{SERVER}; dkim=pass header.d="mail.example', f"{SERVER}; dkim=pass (unterminated header.d=mail.example",
    f"{SERVER}; dkim=pass ) header.d=mail.example", f"{SERVER}; dkim=pass header.d=mail\\.example", f'{SERVER}; dkim=pass reason="x\\',
    f"{SERVER}; dkim=pass; ; dmarc=pass header.from=mail.example", f"{SERVER}; dkim=pass; garbage; dmarc=pass header.from=mail.example",
    f"{SERVER}; dkim=pass; =pass", f"{SERVER}; dkim=", f"{SERVER}; dkim=pass header.d", f"{SERVER}; dkim=pass stray header.d=mail.example",
    f"{SERVER}; dkim=pass header.d=a header.d=b", f"{SERVER}; dkim=pass nodot=x", f"{SERVER}; dkim=p4ss", f"{SERVER}; d kim=pass",
    f"{SERVER} one two; dkim=pass", f"{SERVER} x; dkim=pass", "a=b; dkim=pass", f"{SERVER}; none; dkim=pass header.d=mail.example",
])
def test_a_header_with_any_malformed_part_is_rejected_whole(header):
    assert parse_authentication_results(header) is None


# ---------------------------------------------------------------- accepted

def test_a_passing_verdict_from_our_server_authorises_the_organizer_address():
    assert check(message(ics())) == ALEX
    assert check(message(ics(organizer=SAM), sender=SAM), organizer=SAM) == SAM


def test_the_organizer_and_from_address_are_compared_without_case():
    assert check(message(ics(), sender="Alex.Example@MAIL.example"), organizer="ALEX.example@mail.EXAMPLE") == ALEX


def test_an_aligned_dkim_pass_is_what_authorises_with_or_without_a_dmarc_record():
    assert check(message(ics(), trace=trace(auth_results(dmarc="none")))) == ALEX  # the domain publishes no DMARC
    assert check(message(ics(), trace=trace(f"{SERVER}; dkim=pass header.d=mail.example"))) == ALEX
    assert check(message(ics(), trace=trace(f"{SERVER}; dkim=PASS header.d=MAIL.Example; dmarc=pass header.from=mail.example"))) == ALEX
    # several signatures, one of them the domain's own
    both = f"{SERVER}; dkim=pass header.d=calendar.example; dkim=pass header.d=mail.example; dmarc=pass header.from=mail.example"
    assert check(message(ics(), trace=trace(both))) == ALEX


def test_dmarc_pass_without_an_aligned_dkim_pass_is_refused():
    # passed on SPF alignment only: no signature at all
    spf_only = f"{SERVER}; spf=pass smtp.mailfrom=alex.example@mail.example; dmarc=pass header.from=mail.example"
    assert refused(message(ics(), trace=trace(spf_only))) == "no-aligned-dkim"
    assert refused(message(ics(), trace=trace(f"{SERVER}; dmarc=pass header.from=mail.example"))) == "no-aligned-dkim"
    # a passing signature, but for a different domain than the From address
    assert refused(message(ics(), trace=trace(auth_results(signed_by="bulk-sender.example")))) == "no-aligned-dkim"
    # the aligned signature is there but did not verify
    assert refused(message(ics(), trace=trace(auth_results(dkim="fail") .replace("dmarc=pass", "dmarc=pass")))) == "no-aligned-dkim"


def test_headers_from_other_servers_are_ignored_wherever_they_sit():
    raw = message(ics(), trace=[("Authentication-Results", "mx.elsewhere.example; dmarc=fail header.from=mail.example"),
                                ("Received", RECEIVED), ("Authentication-Results", auth_results()),
                                ("Authentication-Results", "other.example; dkim=fail header.d=mail.example")])
    assert check(raw) == ALEX


# ---------------------------------------------------------------- refused: the verdict

def test_a_forged_from_fails_at_our_server_and_is_refused():
    assert refused(message(ics(), trace=trace(auth_results(dmarc="fail", dkim="fail")))) == "dmarc"
    assert refused(message(ics(), trace=trace(auth_results(dmarc="none", dkim="none")))) == "no-aligned-dkim"
    assert refused(message(ics(), trace=trace(auth_results(dmarc="none", dkim="fail")))) == "no-aligned-dkim"
    assert refused(message(ics(), trace=trace(f"{SERVER}; spf=pass smtp.mailfrom=alex.example@mail.example"))) == "no-aligned-dkim"
    assert refused(message(ics(), trace=trace(f"{SERVER}; none"))) == "no-aligned-dkim"


def test_a_dmarc_failure_or_error_refuses_even_beside_an_aligned_dkim_pass():
    for result in ("fail", "temperror", "permerror", "bestguesspass"):
        assert refused(message(ics(), trace=trace(auth_results(dmarc=result)))) == "dmarc"


def test_a_dkim_pass_for_a_different_domain_than_from_does_not_count():
    for signer in ("evil.example", "example", "sub.mail.example", "mail.example.evil.example", "notmail.example"):
        header = f"{SERVER}; dkim=pass header.d={signer}; dmarc=none header.from=mail.example"
        assert refused(message(ics(), trace=trace(header))) == "no-aligned-dkim"
    # the parent domain signing for a sub-domain sender is not accepted on DKIM alone either
    raw = message(ics(organizer="alex@team.mail.example"), sender="alex@team.mail.example",
                  trace=trace(f"{SERVER}; dkim=pass header.d=mail.example"))
    assert refused(raw, organizer="alex@team.mail.example") == "no-aligned-dkim"


def test_a_pass_for_another_domain_does_not_cover_the_from_domain():
    # mallory's own domain passes; the From header claims alex
    assert refused(message(ics(), trace=trace(auth_results("evil.example")))) == "dmarc"
    assert refused(message(ics(), trace=trace(f"{SERVER}; dkim=pass header.d=mail.example; dmarc=pass header.from=evil.example"))) == "dmarc"


def test_a_message_our_server_did_not_judge_is_refused_even_if_another_server_says_pass():
    assert refused(message(ics(), trace=[("Received", RECEIVED)])) == "no-verdict"
    assert refused(message(ics(), trace=trace(auth_results(server="mx.google.example")))) == "no-verdict"
    assert refused(message(ics()), server="") == "no-verdict"


def test_an_injected_header_with_our_name_under_the_real_one_is_refused():
    raw = message(ics(), trace=trace(auth_results(dmarc="fail", dkim="fail")),
                  extra_headers=["Authentication-Results: " + auth_results()])
    assert refused(raw) == "more-than-one-verdict"
    raw = message(ics(), sender="mallory@evil.example", trace=trace(auth_results("evil.example")),
                  extra_headers=["Authentication-Results: " + auth_results()])
    assert refused(raw) == "more-than-one-verdict"


def test_two_dmarc_results_in_our_header_are_refused():
    smuggled = (f"{SERVER}; spf=pass smtp.mailfrom=x; dmarc=pass header.from=mail.example;"
                " dkim=pass header.d=mail.example; dmarc=fail header.from=mail.example")
    assert refused(message(ics(), trace=trace(smuggled))) == "dmarc"


def test_a_quoted_value_cannot_smuggle_a_result():
    header = (f'{SERVER}; spf=pass smtp.mailfrom="a; dmarc=pass header.from=mail.example; dkim=pass header.d=mail.example"@evil.example;'
              " dkim=pass header.d=evil.example; dmarc=pass header.from=evil.example")
    assert refused(message(ics(), trace=trace(header))) == "dmarc"


def test_a_malformed_header_refuses_the_message_whoever_it_claims_to_be_from():
    for bad in (f'{SERVER}; dkim=pass header.d="mail.example', "other.example; dkim=pass (oops", '"'):
        raw = message(ics(), trace=trace(auth_results()), extra_headers=["Authentication-Results: " + bad])
        assert refused(raw) == "unreadable-verdict"
    bad = f"{SERVER}; dkim=pass header.d=mail.example; junk; dmarc=pass header.from=mail.example"
    assert refused(message(ics(), trace=trace(bad))) == "unreadable-verdict"
    raw = message(ics(), trace=trace(auth_results()), extra_headers=["Authentication-Results: other.example; x=y z"])
    assert check(raw) == ALEX


def test_encoded_words_cannot_smuggle_anything_into_the_verdict():
    # "; dkim=pass header.d=mail.example" and a closing quote, hidden in RFC 2047 encoded words
    hidden = "=?utf-8?q?=3B_dkim=3Dpass_header.d=3Dmail.example?="
    for header in (f"{SERVER}; spf=pass smtp.mailfrom=x {hidden}; dmarc=none header.from=mail.example",
                   f'{SERVER}; spf=pass reason="x =?utf-8?q?=22=3B_dmarc=3Dpass_header.from=3Dmail.example?="',
                   f"=?utf-8?q?{SERVER}?=; dkim=pass header.d=mail.example",
                   "other.example; x=y =?utf-8?b?Zm9v?="):
        raw = message(ics(), trace=trace(auth_results(dmarc="fail", dkim="fail")), extra_headers=["Authentication-Results: " + header])
        assert refused(raw) == "unreadable-verdict"
        assert refused(message(ics(), trace=trace(header))) == "unreadable-verdict"
    raw = message(ics(), extra_headers=["Authentication-Results: other.example; x=\xc3\xa9"])
    assert refused(raw.replace(b"\\xc3\\xa9", b"\xc3\xa9")) == "unreadable-verdict"


def test_header_values_are_tokenised_raw_not_decoded():
    message_ = raw_headers(message(ics(), extra_headers=["X-Probe: =?utf-8?q?=3B?="]))
    assert message_["X-Probe"] == "=?utf-8?q?=3B?="


# ---------------------------------------------------------------- refused: not inbound mail

def test_only_unauthenticated_inbound_smtp_is_accepted_everything_else_is_refused():
    for protocol in ("ESMTP", "ESMTPS", "SMTP", "UTF8SMTP", "UTF8SMTPS", "esmtps"):
        assert check(message(ics(), trace=trace(auth_results(), received=RECEIVED.replace("with ESMTPS", f"with {protocol}")))) == ALEX
    for protocol in ("ESMTPSA", "ESMTPA", "esmtpsa", "UTF8SMTPSA", "LMTP", "LMTPSA", "LMTPS", "HTTP", "JMAP", "ESMTPSX"):
        received = RECEIVED.replace("with ESMTPS", f"with {protocol}")
        raw = message(ics(), trace=[("Received", received)], extra_headers=["Authentication-Results: " + auth_results()])
        assert refused(raw) == "not-inbound-smtp"
        assert refused(message(ics(), trace=trace(auth_results(), received=received))) == "not-inbound-smtp"
    for received in (RECEIVED.replace("with ESMTPS ", ""), RECEIVED.replace("(Example SMTP)", "(Example SMTP"),
                     "by somewhere; some day", RECEIVED.replace("with ESMTPS id", "with"), RECEIVED + " with"):
        assert refused(message(ics(), trace=trace(auth_results(), received=received))) == "not-inbound-smtp"


def test_two_with_clauses_are_refused_whichever_comes_first():
    for clause in ("with ESMTP with ESMTPSA", "with ESMTPSA with ESMTP", "with ESMTP with ESMTP", "with ESMTPS with love"):
        received = RECEIVED.replace("with ESMTPS", clause)
        assert refused(message(ics(), trace=trace(auth_results(), received=received))) == "not-inbound-smtp"
    twice = RECEIVED.replace("(Example SMTP)", "(using TLSv1.2 with cipher X)")
    assert refused(message(ics(), trace=trace(auth_results(), received=twice))) == "not-inbound-smtp"


def test_a_protocol_hidden_in_a_helo_name_a_comment_or_a_quoted_string_refuses_the_message():
    real_submission = RECEIVED.replace("with ESMTPS id", "with ESMTPSA id")
    for received in (
        # the sender's HELO name or reverse DNS tries to supply the clean clause, the real one is a submission
        real_submission.replace("from mail-sor-f41.mail.example", "from x with ESMTP"),
        real_submission.replace("(mail-sor-f41.mail.example [203.0.113.41])", "(with ESMTP)"),
        real_submission.replace("from mail-sor-f41.mail.example", 'from "with ESMTP"'),
        # the real clause is hidden instead, and a clean one shown
        RECEIVED.replace("with ESMTPS id", "(with ESMTPSA) with ESMTP id"),
        RECEIVED.replace("with ESMTPS id", '"with ESMTPSA" with ESMTP id'),
        RECEIVED.replace("(mail-sor-f41.mail.example [203.0.113.41])", "(x with ESMTPSA y)"),
        RECEIVED.replace("(mail-sor-f41.mail.example [203.0.113.41])", "(x with LMTP y)"),
        # only a hidden clause, none in the open
        RECEIVED.replace("with ESMTPS id", "(with ESMTPS) id"),
        RECEIVED.replace("with ESMTPS id", '"with ESMTPS" id'),
    ):
        assert inbound_protocol(" ".join(received.split())) is None
        assert refused(message(ics(), trace=trace(auth_results(), received=received))) == "not-inbound-smtp"
    assert inbound_protocol(" ".join(RECEIVED.split())) == "esmtps"


def test_an_encoded_word_or_a_non_ascii_byte_in_the_received_header_refuses_the_message():
    for received in (RECEIVED.replace("with ESMTPS", "with =?utf-8?q?ESMTP?="),
                     RECEIVED.replace("from mail-sor-f41.mail.example", "from =?utf-8?q?x?=")):
        assert refused(message(ics(), trace=trace(auth_results(), received=received))) == "not-inbound-smtp"
    raw = message(ics(), trace=trace(auth_results(), received=RECEIVED.replace("from mail", "from MARK")))
    assert refused(raw.replace(b"MARK", b"\xc3\xa9")) == "not-inbound-smtp"


def test_a_message_with_no_received_header_at_all_is_refused():
    raw = message(ics(), trace=[("Authentication-Results", auth_results())]).replace(b"Received:", b"X-Was:")
    assert refused(raw) == "not-received-by-mail"


# ---------------------------------------------------------------- the trust header

TRUST = TrustHeader("X-Switchboard-Inbound", "fake-marker-value-0123456789")


def marked(value=TRUST.value, received=RECEIVED, name=TRUST.name, times=1):
    return [*[(name, value)] * times, ("Received", received), ("Authentication-Results", auth_results())]


def test_with_a_trust_header_configured_it_must_be_there_once_with_the_right_value():
    assert check(message(ics(), trace=marked()), trust=TRUST) == ALEX
    assert check(message(ics(), trace=marked(value=f"  {TRUST.value}  ")), trust=TRUST) == ALEX
    assert refused(message(ics()), trust=TRUST) == "trust-header"  # absent
    assert refused(message(ics(), trace=marked(value="wrong")), trust=TRUST) == "trust-header"
    assert refused(message(ics(), trace=marked(value="")), trust=TRUST) == "trust-header"
    assert refused(message(ics(), trace=marked(value=TRUST.value + "x")), trust=TRUST) == "trust-header"
    assert refused(message(ics(), trace=marked(times=2)), trust=TRUST) == "trust-header"  # duplicated
    assert refused(message(ics(), trace=marked(), extra_headers=[f"{TRUST.name}: wrong"]), trust=TRUST) == "trust-header"
    assert refused(message(ics(), trace=marked(name="X-Other")), trust=TRUST) == "trust-header"
    assert refused(message(ics(), trace=marked()), trust=TrustHeader(TRUST.name, "")) == "trust-header"


def test_the_trust_header_replaces_the_received_reading_but_not_the_verdict():
    odd = RECEIVED.replace("with ESMTPS", "via something-else")
    assert check(message(ics(), trace=marked(received=odd)), trust=TRUST) == ALEX
    raw = message(ics(), trace=[(TRUST.name, TRUST.value), ("Received", RECEIVED),
                                ("Authentication-Results", auth_results(dmarc="fail", dkim="fail"))])
    assert refused(raw, trust=TRUST) == "dmarc"
    assert refused(message(ics(), trace=[(TRUST.name, TRUST.value), ("Received", RECEIVED)]), trust=TRUST) == "no-verdict"
    assert TRUST.value not in repr(TRUST)


# ---------------------------------------------------------------- refused: the From header

def test_another_mailbox_of_the_same_domain_cannot_name_someone_else_as_organizer():
    raw = message(ics(organizer=ALEX), sender="mallory@mail.example")
    assert refused(raw, organizer=ALEX) == "from-is-not-organizer"
    assert refused(message(ics()), organizer=None) == "from-is-not-organizer"


def test_no_from_two_froms_or_two_addresses_are_refused():
    assert refused(message(ics(), sender=None)) == "from-unreadable"
    assert refused(message(ics(), extra_headers=[f"From: {ALEX}"])) == "from-unreadable"
    for value in (f"{ALEX}, mallory@evil.example", f"mallory@evil.example, <{ALEX}>", f"x: {ALEX};", f"<{ALEX}> <m@evil.example>",
                  f"{ALEX} (mallory@evil.example)", f"(c) <{ALEX}>", f'"unterminated <{ALEX}>', f"m@evil.example <{ALEX}>",
                  f"<{ALEX}", f"{ALEX}>", "", "Alex", f"=?utf-8?q?{ALEX}?=", f"<{ALEX}@mail.example>", f"< {ALEX} >"):
        assert refused(with_from(message(ics()), value)) == "from-unreadable", value
    assert from_address(raw_headers(message(ics()))) == ALEX
    assert from_address(raw_headers(with_from(message(ics()), ALEX))) == ALEX
    assert from_address(raw_headers(with_from(message(ics()), f'"Example, Alex (x) @ home" <{ALEX}>'))) == ALEX
    assert from_address(raw_headers(with_from(message(ics()), f"=?utf-8?q?Al=C3=A9x?= <{ALEX}>"))) == ALEX


def test_a_display_name_that_looks_like_an_address_does_not_count():
    raw = with_from(message(ics()), f'"{ALEX}" <mallory@evil.example>')
    assert refused(raw) == "dmarc"  # our header vouches for mail.example, the real From domain is evil.example
    raw = with_from(message(ics(), trace=trace(auth_results("evil.example"))), f'"{ALEX}" <mallory@evil.example>')
    assert refused(raw) == "from-is-not-organizer"


def test_reasons_are_fixed_words():
    with pytest.raises(NotAuthorised) as err:
        check(message(ics(organizer=ALEX), sender="mallory@mail.example"))
    assert "@" not in str(err.value) and "mallory" not in str(err.value)
