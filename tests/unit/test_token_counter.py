"""Tests for token counter utility."""

from skyvern.utils.token_counter import count_tokens


class TestCountTokens:
    """Tests for count_tokens function."""

    def test_special_token_text_is_counted_not_raised(self):
        """Customer text can contain a tokenizer's special-token spelling; counting it must not raise."""
        assert count_tokens("before <|endoftext|> after") > count_tokens("before  after")
