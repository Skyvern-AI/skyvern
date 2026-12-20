import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import structlog

from skyvern.forge.prompts import prompt_engine

LOG = structlog.get_logger()

DESCRIPTION_MAX_CHARS = 500
# Long enough that ordinary field names and descriptions never repeat one by chance, short enough
# to catch a truncated or reflowed copy of any instruction sentence.
_ECHO_RUN_WORDS = 8
_CODE_BLOCK = re.compile(r"```.*?```", re.DOTALL)
_NON_WORD = re.compile(r"[^0-9a-z]+")
_SCHEMA_KEYWORDS = frozenset({"type", "properties", "items", "required", "description", "enum", "format", "title"})
# Values under these are literal instance data, not schema, so a "description" key inside them is left as is.
_LITERAL_KEYWORDS = frozenset({"const", "default", "enum", "example", "examples"})
_FIELD_MAP_KEYWORDS = frozenset({"properties", "patternProperties", "$defs", "definitions"})


@dataclass(frozen=True)
class DataSchemaPrompt:
    system_prompt: str
    user_prompt: str


def build_data_schema_prompt(user_input: str, context: dict[str, Any] | None) -> DataSchemaPrompt:
    existing_schema = None
    additional_context = context
    if context:
        raw_schema = context.get("current_schema")
        if raw_schema:
            if isinstance(raw_schema, dict):
                existing_schema = json.dumps(raw_schema, indent=2)
            elif isinstance(raw_schema, str) and raw_schema not in ("null", ""):
                try:
                    existing_schema = json.dumps(json.loads(raw_schema), indent=2)
                except (json.JSONDecodeError, TypeError):
                    LOG.warning("Invalid JSON in current_schema context, ignoring", schema_length=len(raw_schema))
        additional_context = {k: v for k, v in context.items() if k != "current_schema"} or None
    if existing_schema:
        LOG.info(
            "Using existing schema for data schema suggestion",
            schema_length=len(existing_schema),
            has_additional_context=bool(additional_context),
        )
    return DataSchemaPrompt(
        system_prompt=prompt_engine.load_prompt("suggest-data-schema"),
        user_prompt=prompt_engine.load_prompt(
            "suggest-data-schema-request",
            input=user_input,
            additional_context=additional_context,
            existing_schema=existing_schema,
        ),
    )


def _word_runs(text: str) -> set[tuple[str, ...]]:
    words = _NON_WORD.sub(" ", text.casefold()).split()
    return {tuple(words[i : i + _ECHO_RUN_WORDS]) for i in range(len(words) - _ECHO_RUN_WORDS + 1)}


def _texts(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _texts(item)
    elif isinstance(value, list):
        for item in value:
            yield from _texts(item)
    elif isinstance(value, str):
        yield value


def _field_names(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            if key not in _SCHEMA_KEYWORDS:
                yield str(key)
            yield from _field_names(item)
    elif isinstance(value, list):
        for item in value:
            yield from _field_names(item)


def repeats_instructions(output: Any, prompt: DataSchemaPrompt) -> bool:
    """Whether the answer carries an eight-word run of the instruction prose that the caller did not send.

    Field names are also read in order, so a prompt spelled out one word per property is caught. The example
    schemas in the instructions are skipped: copying an example field is a legitimate answer.
    """
    instruction_runs = _word_runs(_CODE_BLOCK.sub(" ", prompt.system_prompt)) - _word_runs(prompt.user_prompt)
    answer_runs = _word_runs(" ".join(_texts(output))) | _word_runs(" ".join(_field_names(output)))
    return not answer_runs.isdisjoint(instruction_runs)


def cap_descriptions(value: Any, *, field_map: bool = False) -> Any:
    if isinstance(value, dict):
        if field_map:
            return {key: cap_descriptions(item) for key, item in value.items()}
        return {
            key: item
            if key in _LITERAL_KEYWORDS
            else item[:DESCRIPTION_MAX_CHARS]
            if key == "description" and isinstance(item, str)
            else cap_descriptions(item, field_map=key in _FIELD_MAP_KEYWORDS)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [cap_descriptions(item) for item in value]
    return value
