"""What one assist run did, kept as a local JSONL log (no screenshots) and turned into a Skyvern workflow on request."""

from __future__ import annotations

import json
import os
import re
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import yaml

from skyvern.schemas.run_enums import RunEngine
from skyvern.schemas.workflows import ComputerUseBlockYAML, WorkflowCreateYAMLRequest, WorkflowDefinitionYAML

MAX_GOAL_STEPS = 60
MAX_TYPED_PREVIEW = 60
MAX_TARGET = 40
# The log never keeps typed text. After the person allows a sign-in, the saved workflow keeps none of it either.
SECRET_CONFIRM = re.compile(
    r"sign[ -]?in|log[ -]?in|password|passcode|credential|2fa|one[- ]time|verification code", re.I
)


def assist_home() -> Path:
    return Path(os.environ.get("SKYVERN_ASSIST_HOME") or Path.home() / ".skyvern-assist")


def private_folder(name: str) -> Path:
    """A folder in Assist's home that only this account can open; mkdir's mode skips the parents it makes."""
    home = assist_home()
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = home / name
    directory.mkdir(mode=0o700, exist_ok=True)
    # Folders made by earlier versions are open to other accounts.
    directory.chmod(0o700)
    return directory


@dataclass
class Step:
    label: str
    action: dict[str, Any]
    latency: float
    act: float
    secret: bool


@dataclass
class Session:
    """The run's request, each action with its latency, what the model said, and each confirm, appended as it
    happens to `<home>/sessions/<timestamp>.jsonl`."""

    request: str
    model: str
    provider: str
    path: Path | None = None
    steps: list[Step] = field(default_factory=list)
    said: list[str] = field(default_factory=list)
    status: str | None = None
    message: str | None = None
    secret_typing: bool = False

    @classmethod
    def start(cls, request: str, model: str, provider: str, log: bool = True) -> Session:
        session = cls(request, model, provider)
        if log:
            session.path = (
                private_folder("sessions") / f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}.jsonl"
            )
            session.path.touch(mode=0o600)
        session.write("start", request=request, model=model, provider=provider)
        return session

    def write(self, kind: str, **fields: Any) -> None:
        if self.path is None:
            return
        with open(self.path, "a", encoding="utf-8") as log:
            log.write(json.dumps({"t": round(time.time(), 3), "kind": kind, **fields}) + "\n")

    def action(self, label: str, action: dict[str, Any], latency: float, act: float) -> None:
        secret = self.secret_typing and action.get("kind") == "type"
        self.steps.append(Step(label, action, latency, act, secret))
        typed = action.get("kind") == "type"
        logged = {**action, "text": f"<{len(str(action.get('text')))} characters>"} if typed else action
        self.write("action", label=label, action=logged, latency=round(latency, 3))

    def model_said(self, text: str) -> None:
        self.said.append(text)
        self.write("model", text=text)

    def confirm(self, action: str, allowed: bool, auto: bool = False) -> None:
        self.secret_typing = self.secret_typing or (allowed and bool(SECRET_CONFIRM.search(action)))
        if auto:
            self.write("confirm", action=action, allowed=allowed, auto_approved=True)
        else:
            self.write("confirm", action=action, allowed=allowed)

    def end(self, status: str, message: str, latency_summary: str, stats: dict[str, Any] | None = None) -> None:
        self.status, self.message = status, message
        self.write("end", status=status, message=message, latency=latency_summary, stats=stats)


def step_line(step: Step) -> str:
    line = action_line(step)
    target = "" if step.secret else str(step.action.get("target") or "")
    if len(target) > MAX_TARGET:
        target = target[:MAX_TARGET] + "..."
    return f"{line} on {target}" if target else line


def action_line(step: Step) -> str:
    action = step.action
    kind = action.get("kind")
    if kind == "type":
        if step.secret:
            return "type the sign-in value (not saved)"
        text = str(action.get("text") or "")
        verb = "replace the text with" if action.get("replace") else "type"
        return f"{verb} {text[:MAX_TYPED_PREVIEW]!r}" + ("..." if len(text) > MAX_TYPED_PREVIEW else "")
    if kind == "key":
        return f"press {'+'.join(action.get('keys') or [])}"
    if kind == "click":
        return {1: "click", 2: "double-click", 3: "triple-click"}.get(int(action.get("repeat") or 1), "click")
    if kind == "scroll":
        return "scroll"
    if kind == "drag":
        return "drag"
    if kind == "wait":
        return f"wait {action.get('seconds')}s"
    if kind == "launch":
        return f"open {action.get('app')}"
    if kind == "select":
        return f"choose {action.get('option')!r}"
    return str(kind)


def goal_text(session: Session) -> str:
    # Coordinates are specific to one screen, so the goal keeps only the sequence of what was done.
    runs: list[list[Any]] = []
    for step in session.steps:
        line = step_line(step)
        if runs and runs[-1][0] == line:
            runs[-1][1] += 1
        else:
            runs.append([line, 1])
    lines = [f"{line} x{count}" if count > 1 else line for line, count in runs]
    if len(lines) > MAX_GOAL_STEPS:
        lines = [*lines[: MAX_GOAL_STEPS - 1], f"... and {len(lines) - MAX_GOAL_STEPS + 1} more steps"]
    goal = [session.request.strip()]
    if lines:
        goal += ["", "When this was done live, the steps were:", *(f"{i}. {line}" for i, line in enumerate(lines, 1))]
    if session.message:
        goal += ["", f"It ended with: {session.message}"]
    return "\n".join(goal)


def workflow_yaml(session: Session, engine: RunEngine = RunEngine.anthropic_cua) -> str:
    title = (session.request.strip().splitlines() or [""])[0][:80] or "Assist session"
    block = ComputerUseBlockYAML(label="assist_session", navigation_goal=goal_text(session), engine=engine)
    request = WorkflowCreateYAMLRequest(
        title=title,
        description="Saved from a skyvern assist session.",
        workflow_definition=WorkflowDefinitionYAML(parameters=[], blocks=[block]),
    )
    body = request.model_dump(mode="json", exclude_none=True, exclude_defaults=True)
    body["workflow_definition"]["blocks"][0].setdefault("block_type", "computer_use")
    body["workflow_definition"]["blocks"][0].setdefault("engine", engine.value)
    return yaml.safe_dump(body, sort_keys=False, allow_unicode=True)


def app_url(base_url: str) -> str:
    override = os.environ.get("SKYVERN_APP_URL")
    if override:
        return override.rstrip("/")
    parsed = urllib.parse.urlparse(base_url)
    host = parsed.hostname or ""
    if host in ("localhost", "127.0.0.1"):
        return f"{parsed.scheme}://{host}:8080"
    if host.startswith("api"):
        return urllib.parse.urlunparse(parsed._replace(netloc=parsed.netloc.replace("api", "app", 1), path=""))
    return base_url.rstrip("/")


def save_workflow(session: Session, http: httpx.Client | None = None) -> str:
    """Create the workflow through the Skyvern API when SKYVERN_API_KEY and SKYVERN_BASE_URL are set, else save the
    YAML under `<home>/workflows/`. Returns a line that says where it went."""
    definition = workflow_yaml(session)
    api_key, base_url = os.environ.get("SKYVERN_API_KEY"), os.environ.get("SKYVERN_BASE_URL")
    if api_key and base_url:
        client = http or httpx.Client(timeout=60)
        try:
            response = client.post(
                f"{base_url.rstrip('/')}/v1/agents",
                json={"yaml_definition": definition},
                headers={"x-api-key": api_key},
            )
        except httpx.HTTPError as error:
            response = None
            failure = f"the request failed ({error})"
        finally:
            if http is None:
                client.close()
        if response is not None and response.status_code == 200:
            permanent_id = response.json().get("workflow_permanent_id")
            session.write("workflow", workflow_permanent_id=permanent_id)
            return f"Saved as workflow {permanent_id}: {app_url(base_url)}/agents/{permanent_id}/build"
        if response is not None:
            failure = f"the API answered {response.status_code}: {response.text[:300]}"
        path = write_local(session, definition)
        return f"Could not create the workflow ({failure}). Saved the YAML to {path} instead."
    path = write_local(session, definition)
    return f"Saved the workflow YAML to {path}. Set SKYVERN_API_KEY and SKYVERN_BASE_URL to create it in Skyvern."


def write_local(session: Session, definition: str) -> Path:
    directory = private_folder("workflows")
    stem = session.path.stem if session.path is not None else datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = directory / f"{stem}.yaml"
    path.write_text(definition, encoding="utf-8")
    session.write("workflow", path=str(path))
    return path
