from switchboard_sdk.auth.lockout import Lockout

NUM = "+15550100001"
OTHER = "+15550100002"
T0 = 1_700_000_000.0
DAY = 86400


def fail(lock, n, *, number=NUM, call="CA1", at=T0):
    for _ in range(n):
        lock.record_failure(number, call, at)


def test_fresh_number_is_allowed_and_not_locked():
    lock = Lockout()
    assert lock.allowed(NUM, "CA1", T0)
    assert lock.locked_until(NUM, T0) is None


def test_two_failures_on_a_call_still_allowed():
    lock = Lockout()
    fail(lock, 2)
    assert lock.allowed(NUM, "CA1", T0)


def test_three_failures_on_a_call_ends_attempts_on_that_call():
    lock = Lockout()
    fail(lock, 3)
    assert not lock.allowed(NUM, "CA1", T0)
    assert not lock.allowed(NUM, "CA1", T0 + 7200)  # per-call limit never resets
    assert lock.locked_until(NUM, T0) is None  # the number itself is not locked


def test_per_call_limit_does_not_block_a_new_call():
    lock = Lockout()
    fail(lock, 3)
    assert lock.allowed(NUM, "CA2", T0 + 60)


def test_per_call_limit_is_configurable():
    lock = Lockout(per_call=1)
    fail(lock, 1)
    assert not lock.allowed(NUM, "CA1", T0)


def test_four_failures_in_an_hour_do_not_lock():
    lock = Lockout()
    fail(lock, 2, call="CA1")
    fail(lock, 2, call="CA2", at=T0 + 60)
    assert lock.locked_until(NUM, T0 + 60) is None
    assert lock.allowed(NUM, "CA3", T0 + 120)


def test_five_failures_in_an_hour_lock_the_number_for_a_day():
    lock = Lockout()
    fail(lock, 3, call="CA1")
    fail(lock, 2, call="CA2", at=T0 + 600)
    assert lock.locked_until(NUM, T0 + 600) == T0 + 600 + DAY
    # every call is refused, including brand-new ones
    assert not lock.allowed(NUM, "CA2", T0 + 601)
    assert not lock.allowed(NUM, "CA3", T0 + 601)
    assert not lock.allowed(NUM, "CA4", T0 + 600 + DAY - 1)


def test_locked_number_stays_locked_after_a_success():
    """A correct code during the lock must not open the door."""
    lock = Lockout()
    fail(lock, 3, call="CA1")
    fail(lock, 2, call="CA2")
    lock.record_success(NUM, "CA3", T0 + 10)
    assert not lock.allowed(NUM, "CA3", T0 + 10)
    assert lock.locked_until(NUM, T0 + 10) == T0 + DAY


def test_failures_spread_over_more_than_an_hour_do_not_lock():
    lock = Lockout()
    fail(lock, 2, call="CA1", at=T0)
    fail(lock, 2, call="CA2", at=T0 + 1800)
    # first two are exactly 3600 s old: outside the window
    fail(lock, 1, call="CA3", at=T0 + 3600)
    assert lock.locked_until(NUM, T0 + 3600) is None
    assert lock.allowed(NUM, "CA3", T0 + 3600)


def test_fifth_failure_just_inside_the_hour_locks():
    lock = Lockout()
    fail(lock, 2, call="CA1", at=T0)
    fail(lock, 2, call="CA2", at=T0 + 1800)
    fail(lock, 1, call="CA3", at=T0 + 3599)
    assert lock.locked_until(NUM, T0 + 3599) == T0 + 3599 + DAY


def test_lock_expires_after_lock_seconds():
    lock = Lockout()
    fail(lock, 3, call="CA1")
    fail(lock, 2, call="CA2")
    assert lock.locked_until(NUM, T0 + DAY - 1) == T0 + DAY
    assert lock.locked_until(NUM, T0 + DAY) is None
    assert lock.allowed(NUM, "CA9", T0 + DAY)
    # a call that hit its per-call limit stays closed even after the lock lifts
    assert not lock.allowed(NUM, "CA1", T0 + DAY)


def test_lock_seconds_is_configurable():
    lock = Lockout(lock_seconds=7200)
    fail(lock, 3, call="CA1")
    fail(lock, 2, call="CA2")
    assert lock.locked_until(NUM, T0) == T0 + 7200
    assert not lock.allowed(NUM, "CA3", T0 + 7199)
    assert lock.allowed(NUM, "CA3", T0 + 7200)


def test_per_hour_is_configurable():
    lock = Lockout(per_hour=2)
    fail(lock, 2)
    assert lock.locked_until(NUM, T0) == T0 + DAY


def test_failures_while_locked_do_not_extend_the_lock():
    lock = Lockout()
    fail(lock, 3, call="CA1")
    fail(lock, 2, call="CA2")
    fail(lock, 1, call="CA3", at=T0 + 1000)
    assert lock.locked_until(NUM, T0 + 1000) == T0 + DAY


def test_success_does_not_clear_hourly_failure_history():
    lock = Lockout()
    fail(lock, 2, call="CA1")
    fail(lock, 2, call="CA2", at=T0 + 60)
    lock.record_success(NUM, "CA3", T0 + 120)
    assert lock.allowed(NUM, "CA3", T0 + 120)
    fail(lock, 1, call="CA4", at=T0 + 180)
    assert lock.locked_until(NUM, T0 + 180) == T0 + 180 + DAY
    assert not lock.allowed(NUM, "CA5", T0 + 181)


def test_success_does_not_reset_the_per_call_count():
    lock = Lockout()
    fail(lock, 2)
    lock.record_success(NUM, "CA1", T0 + 1)
    fail(lock, 1, at=T0 + 2)
    assert not lock.allowed(NUM, "CA1", T0 + 3)


def test_numbers_are_independent():
    lock = Lockout()
    fail(lock, 3, call="CA1")
    fail(lock, 2, call="CA2")
    assert lock.allowed(OTHER, "CA7", T0)
    assert lock.locked_until(OTHER, T0) is None
