"""What is filled into a PDF page's form fields. The page's own text holds only what is printed on it."""

import time
from typing import Any, NamedTuple

from pypdf import PdfReader
from pypdf.generic import ArrayObject, DictionaryObject, EncodedStreamObject, StreamObject, is_null_or_none

_HIDDEN_OR_NOT_ON_SCREEN = 1 << 1 | 1 << 5
_RADIO_BUTTON = 1 << 15
_PUSH_BUTTON = 1 << 16

# A crafted PDF can hold any number of annotations, of parents above a field, and of options chosen in it.
_MAX_ANNOTATIONS = 20_000
_MAX_PARENTS = 50
_MAX_CHOSEN_OPTIONS = 50
_MAX_SECONDS = 5.0


class FormScan(NamedTuple):
    # None when the form could not be read.
    pages_filled_in: int | None
    # At a limit, so more pages can have a filled field.
    stopped: bool


def _entry(holder: DictionaryObject, key: str) -> Any:
    """Return what stands under the key. A null, or a reference to nothing, is no entry."""
    value = holder[key] if key in holder else None
    return None if is_null_or_none(value) else value


def _inherited(field: DictionaryObject, key: str) -> Any:
    for _ in range(_MAX_PARENTS):
        value, parent = _entry(field, key), _entry(field, "/Parent")
        if value is not None or not isinstance(parent, DictionaryObject):
            return value
        field = parent
    return None


def _has_area(rect: Any) -> bool:
    """Return whether the rectangle shows anything. Some forms hide a field with a width or a height of 0."""
    if not isinstance(rect, ArrayObject) or len(rect) != 4:
        return False
    x0, y0, x1, y1 = (float(number.get_object()) for number in rect)
    return x0 != x1 and y0 != y1


def _has_text(value: Any) -> bool:
    value = value.get_object()
    if isinstance(value, StreamObject):
        # Not decoded: a small file can hold gigabytes in its streams.
        return isinstance(value, EncodedStreamObject) or bool(value.get_data())
    if isinstance(value, bytes):
        value = value.decode("latin-1")
    return not is_null_or_none(value) and bool(str(value).strip())


def _is_filled_in(widget: Any) -> bool:
    """Return whether a person sees a text, a choice, a tick or a dot in this form field."""
    if (
        not isinstance(widget, DictionaryObject)
        or _entry(widget, "/Subtype") != "/Widget"
        or not _has_area(_entry(widget, "/Rect"))
        or int(_entry(widget, "/F") or 0) & _HIDDEN_OR_NOT_ON_SCREEN
    ):
        return False
    kind, flags, value, state = (_inherited(widget, key) for key in ("/FT", "/Ff", "/V", "/AS"))
    if kind == "/Btn" and not int(flags or 0) & _PUSH_BUTTON:
        if state is None and not int(flags or 0) & _RADIO_BUTTON:
            state = value
        return state not in (None, "/Off")
    if kind in ("/Tx", "/Ch") and value is not None:
        entries = value[:_MAX_CHOSEN_OPTIONS] if isinstance(value, ArrayObject) else [value]
        return any(_has_text(entry) for entry in entries)
    return False


def scan_form(reader: PdfReader) -> FormScan:
    """Count the pages with a filled form field."""
    deadline = time.monotonic() + _MAX_SECONDS
    annotations_left = _MAX_ANNOTATIONS
    pages_filled_in = 0
    for page in reader.pages:
        annotations = _entry(page, "/Annots")
        for annotation in annotations if isinstance(annotations, ArrayObject) else []:
            if not annotations_left or time.monotonic() > deadline:
                return FormScan(pages_filled_in, stopped=True)
            annotations_left -= 1
            if _is_filled_in(annotation.get_object()):
                pages_filled_in += 1
                break
    return FormScan(pages_filled_in, stopped=False)
