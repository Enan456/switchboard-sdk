from switchboard_sdk.auth.tiers import Tier


def test_tiers_are_ordered():
    assert Tier.ANONYMOUS < Tier.KNOWN < Tier.ADMIN < Tier.ADMIN_DESTRUCTIVE
