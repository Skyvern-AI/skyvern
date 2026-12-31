from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from skyvern.forge.sdk.db.enums import WorkflowRunTriggerType
from skyvern.forge.sdk.workflow.models.validators import TAG_VALUE_MAX_LENGTH

INTEGRATION_PLATFORM_RUN_TAG_KEY = "skyvern.integration_platform"
# The names of the inputs that an event filled in this run, with a space between them, and never their values.
EVENT_INPUTS_RUN_TAG_KEY = "skyvern.event_inputs"
# No input that a text can name is called like one of these, because of the hyphen.
EVERY_INPUT = "every-input"
NO_INPUT = "no-input"


class TagSource(StrEnum):
    """Provenance source for a tag-event row."""

    MANUAL = "manual"  # set by a person through the UI or API
    BULK_APPLY = "bulk_apply"  # set as part of a multi-workflow bulk operation
    BACKFILL = "backfill"  # written by a one-off migration/script over existing rows
    INHERITED = "inherited"  # copied from a parent (e.g. folder) rather than set directly
    IMPORT = "import"  # ingested from an external system
    SYSTEM = "system"  # written by Skyvern-owned automation, not a public caller


class TagEventType(StrEnum):
    """Kind of state change recorded in the event log.

    DELETE events have value=NULL and carry their own attribution
    (set_by / set_at / source).
    """

    SET = "set"
    DELETE = "delete"


class CallerType(StrEnum):
    USER = "user"
    API_KEY = "api_key"
    SYSTEM = "system"


def event_inputs_tag(names: Iterable[str]) -> str:
    """The value that holds these names. If it can't hold each of them, every input counts."""
    names = list(names)
    value = " ".join(names) or NO_INPUT
    return value if all(map(str.isidentifier, names)) and len(value) <= TAG_VALUE_MAX_LENGTH else EVERY_INPUT


def event_input_names(tag: str | None, every_name: Iterable[str]) -> frozenset[str]:
    """The names behind the tag of a run, whose inputs are called ``every_name``."""
    return frozenset(every_name) if tag == EVERY_INPUT else frozenset((tag or "").split()) - {NO_INPUT}


def event_inputs_of_run(tags: Mapping[str, str], trigger_type: WorkflowRunTriggerType | None) -> str | None:
    """The tag of a run, to hand on to a run that repeats it. An event's run without a tag counts every input."""
    return tags.get(EVENT_INPUTS_RUN_TAG_KEY) or (EVERY_INPUT if trigger_type == WorkflowRunTriggerType.event else None)


@dataclass(frozen=True)
class TagWriteContext:
    """Attribution persisted on each tag event row.

    ``caller_type`` and ``set_at`` are nullable for backfill scripts.
    """

    caller_id: str
    source: TagSource
    caller_type: CallerType | None = None
    set_at: datetime | None = None
