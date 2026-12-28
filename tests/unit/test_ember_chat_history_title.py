from skyvern.forge.sdk.db.utils import escape_like_term, summarize_ember_chat_title


def test_long_content_is_truncated_with_ellipsis() -> None:
    content = "a" * 500
    title = summarize_ember_chat_title(content, max_length=120)
    assert len(title) == 120
    assert title.endswith("…")


def test_escape_like_term_escapes_metacharacters() -> None:
    assert escape_like_term("100%") == "100\\%"
    assert escape_like_term("a_b") == "a\\_b"
    assert escape_like_term("c\\d") == "c\\\\d"


def test_escape_like_term_escapes_backslash_before_wildcards() -> None:
    assert escape_like_term("\\%_") == "\\\\\\%\\_"
