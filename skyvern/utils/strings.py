import keyword
import os
import random
import re
import string
import unicodedata
import uuid
from collections.abc import Iterable, Sequence
from html.entities import html5

RANDOM_STRING_POOL = string.ascii_letters + string.digits


UNTRUSTED_WEB_PAGE_DATA_BEGIN = "BEGIN_UNTRUSTED_WEB_PAGE_DATA"
UNTRUSTED_WEB_PAGE_DATA_END = "END_UNTRUSTED_WEB_PAGE_DATA"
_UNTRUSTED_WEB_PAGE_DATA_SENTINELS = (
    UNTRUSTED_WEB_PAGE_DATA_BEGIN,
    UNTRUSTED_WEB_PAGE_DATA_END,
)
_NEUTRALIZED_UNTRUSTED_WEB_PAGE_DATA_SENTINEL = "UNTRUSTED_BLOCK_SENTINEL_REMOVED"

# A `{` ends it unless it starts a value, because `(600px<width) {` in a style sheet starts no tag.
# Without the possessive `*+`, a tag of 2 MB takes gigabytes of memory.
_HTML_TAG = re.compile(r"""<[a-zA-Z](?:"[^"]*"|'[^']*'|[^>{]|(?<=[={])\{)*+""")
# A number with too many digits is no character.
_AMPERSAND_IN_TAG = re.compile(r"&(?=(\w*[^\W_][;=]?)|#[0-9]{100})", re.ASCII)
# A `<wbr>` only shows where a long address may break.
_WBR = r"</?(?i:wbr)\b[^<>]*+>"
# `&nbsp`, `&lt`, `&gt` and `&quot` end an address, because they often stand behind one.
_REST_OF_ADDRESS = rf"(?:[^\s<>&]++|{_WBR}|&(?!nbsp|(?:[lg]t|quot)\b(?![^\s&;]*=)))*+"
_TAG_OR_ADDRESS = re.compile(rf"{_HTML_TAG.pattern}|://(?:[^\s<>&/?#]++|{_WBR})++[/?#]{_REST_OF_ADDRESS}")
# The `#` of `&#160;` starts no parameters.
_PARAMETERS = re.compile(rf"(?<!&)[?#](?=[^\s<>=?#]++=){_REST_OF_ADDRESS}")
_AMPERSAND_IN_PARAMETERS = re.compile(r"&(?=(\w+;)|\w\w)", re.ASCII)
# A word that begins like the name of a character, as in `rules&regulations`, but not `&quotas is&quot` or
# `&ltd.smith@example.com&gt`.
_WORD = (
    r"(?:cent|copy|curren|degr|divide|eth|macr|micro|not|para|pound|reg|sect|thorn|times)[a-z_]"
    r"|ampli|(?:quot(?:e[ds]?|ations?|ing)|(?<=\w&)quotas?)(?![a-z])|gtm\b|lt[dv]\b(?!\.\w)|[A-Z]{3}"
)
_AMPERSAND = re.compile(rf"&(?=\w{{3,}}=|#[0-9]{{100}}|((?:{_WORD})\w*;?))", re.ASCII)


def generate_random_string(length: int = 5) -> str:
    # Use the os.urandom(16) as the seed
    random.seed(os.urandom(16))
    return "".join(random.choices(RANDOM_STRING_POOL, k=length))


def is_uuid(string: str) -> bool:
    try:
        uuid.UUID(string)
        return True
    except ValueError:
        return False


def canonical_uuid_or_original(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return value


def normalize_dns_name(value: str) -> str:
    return value.rstrip(".").casefold()


def sanitize_identifier(value: str, default: str = "identifier") -> str:
    """Sanitizes a string to be a valid Python/Jinja2 identifier.

    Replaces non-alphanumeric characters (except underscores) with underscores,
    collapses consecutive underscores, strips leading/trailing underscores,
    and prepends an underscore if the result starts with a digit.

    Args:
        value: The raw value to sanitize.
        default: Fallback value if everything is stripped.

    Returns:
        A sanitized string that is a valid Python identifier.
    """
    sanitized = re.sub(r"[^a-zA-Z0-9_]", "_", value)
    sanitized = re.sub(r"_+", "_", sanitized)
    sanitized = sanitized.strip("_")

    if sanitized and sanitized[0].isdigit():
        sanitized = "_" + sanitized

    if not sanitized:
        sanitized = default

    # `class`, `for`, `None`, ... pass the character rules above unchanged but are not
    # usable as variable names, so a label/key called "class" would produce
    # `{{ class }}` in a prompt and `class = ...` in a generated script.
    if keyword.iskeyword(sanitized):
        sanitized = f"{sanitized}_"

    return sanitized


def join_phrases(items: Sequence[str], conjunction: str, *, serial_comma: bool = True) -> str:
    if len(items) <= 2:
        return f" {conjunction} ".join(items)
    return f"{', '.join(items[:-1])}{',' if serial_comma else ''} {conjunction} {items[-1]}"


def escape_page_text(text: str) -> str:
    """Keep page text from reading as a tag in the rendered page tree. Every other character stays, because models
    copy the text and the copy is compared with the page."""
    # `escape_code_fences` applies NFKC to a whole prompt later: it turns \uff1c and \ufe64 into <, \uff02 into ", and
    # can join \u0338 with the > before a text. On these short texts, `str.translate` takes several times as long.
    return (
        str.replace(text, "<", "&lt;")  # Not `text.replace`: a `Markup` text would escape the entity again.
        .replace("\uff1c", "&lt;")
        .replace("\ufe64", "&lt;")
        .replace("\u0338", "&#x338;")
    )


def escape_page_attribute(value: str) -> str:
    return escape_page_text(value).replace('"', "&quot;").replace("\uff02", "&quot;")


def _escape_unless_named(ampersand: re.Match[str]) -> str:
    return "&" if ampersand[1] in html5 else "&amp;"


def _escape_as_in_a_tag(part: re.Match[str]) -> str:
    return _AMPERSAND_IN_TAG.sub(_escape_unless_named, part[0])


def escape_ampersands(html: str) -> str:
    """Escape the `&` of addresses and words that a parser would read as characters: `?a=1&region` as `?a=1®ion`, and
    `rules&regulations` as `rules®ulations`."""
    html = _TAG_OR_ADDRESS.sub(_escape_as_in_a_tag, html)
    html = _PARAMETERS.sub(lambda found: _AMPERSAND_IN_PARAMETERS.sub(_escape_unless_named, found[0]), html)
    return _AMPERSAND.sub(_escape_unless_named, html)


def escape_ampersands_in_tags(html: str) -> str:
    """Escape each `&` in a tag that starts no character. Python's parser before 3.13.4 reads `&region=` there as
    `®ion=`."""
    return _HTML_TAG.sub(_escape_as_in_a_tag, html)


def page_tree_forms(forms: Iterable[str]) -> set[str]:
    """The given spellings of a value, each also as it stands in the text and in an attribute of a page tree."""
    return {written for form in forms for written in (form, escape_page_text(form), escape_page_attribute(form))}


def escape_code_fences(text: str | None, escape_quotes: bool = False) -> str:
    """Neutralize Markdown code-fence delimiters so fenced untrusted content
    can't break out of the fence and inject instructions. ``escape_quotes`` also
    rewrites ``"`` to ``'`` for values rendered inside a ``"..."`` literal
    (lossy, but harmless for the prompt).
    """
    if text is None:
        return ""
    text = unicodedata.normalize("NFKC", text)
    # Space out the whole run, not just the first three chars: replacing each
    # "```" in isolation leaves a trailing backtick that re-seams with the rest
    # of a longer run (e.g. 5 backticks), reforming an intact fence.
    text = re.sub(r"`{3,}|~{3,}", lambda m: " ".join(m.group()), text)
    if escape_quotes:
        text = text.replace('"', "'")
    return text


def neutralize_untrusted_web_page_data_sentinels(text: str) -> str:
    for sentinel in _UNTRUSTED_WEB_PAGE_DATA_SENTINELS:
        text = text.replace(sentinel, _NEUTRALIZED_UNTRUSTED_WEB_PAGE_DATA_SENTINEL)
    return text


def boundary_delimited_present(needle: str, haystack: str) -> bool:
    if not needle or not haystack:
        return False
    length = len(needle)
    start = 0
    while True:
        idx = haystack.find(needle, start)
        if idx == -1:
            return False
        before_ok = idx == 0 or not haystack[idx - 1].isalnum()
        after_index = idx + length
        after_ok = after_index == len(haystack) or not haystack[after_index].isalnum()
        if before_ok and after_ok:
            return True
        start = idx + 1
