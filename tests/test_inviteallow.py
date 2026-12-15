"""The invite allowlist: exact addresses and exact domains, nothing looser. Fictional addresses."""
import pytest

from switchboard_sdk.meetings.inviteallow import InviteAllow, address_key, domain_key, who

ALLOW = InviteAllow.parse("Owner17@Mail.Example, studio.example ,garden.example,")


def test_an_exact_address_matches_whatever_the_case():
    for address in ("owner17@mail.example", "OWNER17@MAIL.EXAMPLE", " Owner17@Mail.Example ", "owner17@mail.example."):
        assert ALLOW.permits(address)


@pytest.mark.parametrize("lookalike", [
    "owner17@mail.example.evil.example", "owner17+x@mail.example", "owner.17@mail.example", "owner17@sub.mail.example",
    "owner170@mail.example", "xowner17@mail.example", "owner17@mail.examplee", "owner17@evil.example",
    "owner17@mail.example@evil.example", "evil@example@owner17@mail.example", '"owner17@mail.example" <m@evil.example>',
    "owner17@mail.example <m@evil.example>", "owner17", "@mail.example", "owner17@", "", None, 7,
    "owner17@mail.example, m@evil.example", "ｏwner17@mail.example", "owner17@maіl.example",
])
def test_lookalikes_of_an_address_do_not_match(lookalike):
    assert not ALLOW.permits(lookalike)


def test_a_trailing_newline_is_only_white_space():
    assert address_key("owner17@mail.example\n") == "owner17@mail.example"


def test_a_domain_entry_matches_any_mailbox_at_exactly_that_domain():
    for address in ("anyone@studio.example", "Someone.Else+tag@STUDIO.Example", "x@garden.example"):
        assert ALLOW.permits(address)


@pytest.mark.parametrize("lookalike", [
    "x@x.studio.example", "x@studio.example.evil.example", "x@notstudio.example", "x@studio.examples", "x@tudio.example",
    "x@studio-example", "x@example", "studio.example", "x@studio.example@evil.example",
])
def test_subdomains_suffixes_and_near_misses_of_a_domain_do_not_match(lookalike):
    assert not ALLOW.permits(lookalike)


def test_a_trailing_dot_is_the_same_domain():
    assert ALLOW.permits("x@studio.example.")


def test_an_address_entry_does_not_open_its_whole_domain():
    assert not ALLOW.permits("someone.else@mail.example")


def test_domains_are_compared_in_idna_form():
    allow = InviteAllow.parse("bücher.example, owner@Ünïcode.example")
    assert allow.domains == {"xn--bcher-kva.example"}
    assert allow.permits("x@BÜCHER.example") and allow.permits("x@xn--bcher-kva.example")
    assert allow.permits("owner@" + "ünïcode.example".encode("idna").decode())
    assert not allow.permits("x@bucher.example")
    assert domain_key("exa mple.com") is None and domain_key("a..b") is None and domain_key("-a.example") is None


def test_an_empty_list_permits_nobody():
    for text in ("", " , ,", None):
        allow = InviteAllow.parse(text)
        assert not allow and not allow.permits("owner17@mail.example")
    assert ALLOW


@pytest.mark.parametrize("bad", ["not a domain", "a@b@c", "@mail.example", "owner@", "*.studio.example", "studio", "x@y z.example", ".example"])
def test_a_malformed_entry_is_an_error_that_does_not_echo_it(bad):
    with pytest.raises(ValueError) as err:
        InviteAllow.parse(f"owner17@mail.example,{bad}")
    assert "entry 2" in str(err.value) and bad not in str(err.value)


def test_log_tags_and_reprs_show_no_address():
    assert who("owner17@mail.example") == who("owner17@mail.example") != who("other@mail.example")
    assert "@" not in who("owner17@mail.example") and "owner" not in who("owner17@mail.example")
    assert "owner" not in repr(ALLOW) and "studio" not in repr(ALLOW)
