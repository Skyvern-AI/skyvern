import json
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, BinaryIO

from pydantic_core import to_json

from skyvern.forge.sdk.workflow.reached_download_target import REGISTERED_DOWNLOAD_OUTPUT_KEYS

PIECES = "pieces"
MAX_LINK_LENGTH = 8192
_EXTRACTED = "extracted_information"
SCREENSHOT_OUTPUT_KEYS = ("task_screenshots", "workflow_screenshots")
SCREENSHOT_ID_OUTPUT_KEYS = ("task_screenshot_artifact_ids", "workflow_screenshot_artifact_ids")
# Add any new output key that the API process reads here, so that the split keeps it visible.
_FILE_KEYS = frozenset(
    (*REGISTERED_DOWNLOAD_OUTPUT_KEYS, *SCREENSHOT_OUTPUT_KEYS, *SCREENSHOT_ID_OUTPUT_KEYS, "artifact_url")
)
_READ_KEYS = _FILE_KEYS | {_EXTRACTED}


class _Splitter:
    def __init__(
        self, pieces: BinaryIO, nonce: str, link_marks: tuple[str, ...], prepare: Callable[[Any], Any] | None
    ) -> None:
        self.pieces = pieces
        self.nonce = nonce
        self.link_marks = link_marks
        self.prepare = prepare
        self.file_tokens: dict[tuple[str, bool], str] = {}

    def split_text(self, text: str) -> Any:
        value = json.loads(text)
        if r"\/" in text or (r"\u00" in text and re.search(r"\\u00[2-7][0-9a-fA-F]", text)):
            self.marks = self.link_marks
            read = True
        else:
            self.marks = tuple(mark for mark in self.link_marks if mark in text)
            read = bool(self.marks) or any(f'"{key}"' in text for key in _READ_KEYS)
        kept = self._kept(value) if read else None
        return self._unread(value) if kept is None else kept

    def _piece(self, items: list[Any], *, url: bool = False) -> str:
        if self.prepare is not None:
            items = [self.prepare({"url": items[0]})["url"]] if url else self.prepare(items)
        data = memoryview(to_json(items, by_alias=True, inf_nan_mode="null"))[1:-1]
        offset = self.pieces.tell()
        self.pieces.write(data)
        return f"{self.nonce}:{offset}:{len(data)}"

    def _unread(self, value: Any, key: str | None = None) -> Any:
        if isinstance(value, (dict, list)) and value:
            return [self._piece(value)] if key == _EXTRACTED and isinstance(value, list) else self._piece([value])
        if isinstance(value, str) and len(value) > (MAX_LINK_LENGTH if key == "url" else 256):
            return self._piece([value], url=key == "url")
        return value

    def _file_value(self, value: Any, key: str | None = None) -> Any:
        if isinstance(value, dict):
            return {name: self._file_value(child, name) for name, child in value.items()}
        if isinstance(value, list):
            return [self._file_value(child) for child in value]
        if isinstance(value, str) and len(value) > MAX_LINK_LENGTH:
            cache_key = (value, self.prepare is not None and key == "url")
            if cache_key not in self.file_tokens:
                self.file_tokens[cache_key] = self._piece([value], url=key == "url")
            return self.file_tokens[cache_key]
        return value

    def _kept(self, value: Any) -> Any:
        """Return None if no part of this subtree needs to stay visible."""
        if isinstance(value, str):
            if self.marks and len(value) <= MAX_LINK_LENGTH and any(mark in value for mark in self.marks):
                return value
        elif isinstance(value, dict):
            parts = {}
            for key, child in value.items():
                if key in _FILE_KEYS:
                    parts[key] = self._file_value(child, key)
                elif (part := self._kept(child)) is not None:
                    parts[key] = part
            if parts or _EXTRACTED in value:
                return {key: parts[key] if key in parts else self._unread(child, key) for key, child in value.items()}
        elif isinstance(value, list):
            shown = []
            start = 0
            for index, child in enumerate(value):
                if (part := self._kept(child)) is None:
                    continue
                if start < index:
                    shown.append(self._piece(value[start:index]))
                shown.append(part)
                start = index + 1
            if shown:
                if start < len(value):
                    shown.append(self._piece(value[start:]))
                return shown
        return None


def split_outputs(
    folder: str, count: int, nonce: str, link_marks: tuple[str, ...], prepare: Callable[[Any], Any] | None
) -> list[Any]:
    if hasattr(os, "nice"):
        os.nice(10)
    skeletons = []
    with (Path(folder) / PIECES).open("wb") as pieces:
        for index in range(count):
            path = Path(folder) / f"{index}.json"
            text = path.read_text(encoding="utf-8")
            skeletons.append(_Splitter(pieces, nonce, link_marks, prepare).split_text(text))
            del text
    return skeletons
