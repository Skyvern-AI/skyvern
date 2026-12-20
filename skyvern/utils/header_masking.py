from skyvern.utils.secret_headers import SECRET_HEADER_MASK
from skyvern.utils.templating import is_full_template_reference


def mask_literal_header_values(headers: dict[str, str] | None) -> dict[str, str] | None:
    """Like ``mask_header_values``, but a value that is one bare parameter reference (``{{ token }}``) stays visible."""
    if not headers:
        return headers
    return {
        key: value if value == "" or is_full_template_reference(value) else SECRET_HEADER_MASK
        for key, value in headers.items()
    }
