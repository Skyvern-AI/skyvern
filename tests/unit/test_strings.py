import random

from skyvern.utils.strings import RANDOM_STRING_POOL, generate_random_string


def test_generate_random_string_returns_requested_length_from_pool() -> None:
    assert len(generate_random_string()) == 5
    value = generate_random_string(length=32)
    assert len(value) == 32
    assert set(value) <= set(RANDOM_STRING_POOL)


def test_generate_random_string_leaves_global_random_state_untouched() -> None:
    random.seed(1234)
    expected = [random.random() for _ in range(3)]

    random.seed(1234)
    generate_random_string()
    assert [random.random() for _ in range(3)] == expected
