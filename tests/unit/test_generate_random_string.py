import random
import string

import pytest

from skyvern.utils.strings import generate_random_string


def test_generate_random_string_shape() -> None:
    value = generate_random_string(length=12)
    assert len(value) == 12
    assert set(value) <= set(string.ascii_letters + string.digits)
    assert generate_random_string(length=0) == ""


def test_generate_random_string_rejects_negative_length() -> None:
    with pytest.raises(ValueError, match="length must not be negative"):
        generate_random_string(length=-1)


def test_generate_random_string_does_not_reseed_global_random() -> None:
    random.seed(1234)
    expected = [random.random() for _ in range(3)]

    random.seed(1234)
    generate_random_string(length=16)
    assert [random.random() for _ in range(3)] == expected
