import pytest

from security import rate_limit, reset_rate_limit, clear_all_rate_limits


@pytest.fixture(autouse=True)
def _clean():
    clear_all_rate_limits()
    yield
    clear_all_rate_limits()


def test_allows_up_to_the_limit():
    for i in range(5):
        assert rate_limit("login", "eli", 5, 900, now=1000) is True, f"attempt {i + 1} blocked"


def test_blocks_the_attempt_after_the_limit():
    for _ in range(5):
        rate_limit("login", "eli", 5, 900, now=1000)
    assert rate_limit("login", "eli", 5, 900, now=1000) is False


def test_the_window_expires():
    for _ in range(5):
        rate_limit("login", "eli", 5, 900, now=1000)
    assert rate_limit("login", "eli", 5, 900, now=1000) is False
    assert rate_limit("login", "eli", 5, 900, now=1901) is True


def test_identifiers_are_counted_separately():
    for _ in range(5):
        rate_limit("login", "eli", 5, 900, now=1000)
    assert rate_limit("login", "eli", 5, 900, now=1000) is False
    assert rate_limit("login", "mallory", 5, 900, now=1000) is True


def test_buckets_are_counted_separately():
    for _ in range(5):
        rate_limit("login", "eli", 5, 900, now=1000)
    assert rate_limit("login", "eli", 5, 900, now=1000) is False
    assert rate_limit("pin", "eli", 5, 900, now=1000) is True


def test_reset_clears_the_counter():
    for _ in range(5):
        rate_limit("login", "eli", 5, 900, now=1000)
    assert rate_limit("login", "eli", 5, 900, now=1000) is False
    reset_rate_limit("login", "eli")
    assert rate_limit("login", "eli", 5, 900, now=1000) is True


def test_reset_on_an_unknown_identifier_does_not_raise():
    reset_rate_limit("login", "nobody")


def test_a_none_identifier_is_still_counted():
    """A missing username must not become a free pass."""
    for _ in range(5):
        rate_limit("login", None, 5, 900, now=1000)
    assert rate_limit("login", None, 5, 900, now=1000) is False
