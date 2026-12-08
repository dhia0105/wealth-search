from app.observability import pseudonymise_ip


def test_no_key_means_no_ip():
    assert pseudonymise_ip("203.0.113.7", None) is None
    assert pseudonymise_ip(None, "key") is None


def test_keyed_hash_is_stable_and_not_reversible_without_the_key():
    first = pseudonymise_ip("203.0.113.7", "key-a")
    assert first == pseudonymise_ip("203.0.113.7", "key-a")  # correlate activity
    assert first != pseudonymise_ip("203.0.113.8", "key-a")
    assert first != pseudonymise_ip("203.0.113.7", "key-b")  # useless without the key
    assert first is not None and len(first) == 64 and "203" not in first
