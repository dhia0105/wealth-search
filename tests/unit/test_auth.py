from app.auth import API_KEY_PREFIX, generate_api_key, hash_api_key


def test_generated_keys_are_unique_and_prefixed():
    keys = {generate_api_key() for _ in range(100)}
    assert len(keys) == 100
    assert all(k.startswith(API_KEY_PREFIX) and len(k) > 40 for k in keys)


def test_hash_is_deterministic_hex_sha256():
    assert hash_api_key("ws_abc") == hash_api_key("ws_abc")
    assert hash_api_key("ws_abc") != hash_api_key("ws_abd")
    assert len(hash_api_key("ws_abc")) == 64
