"""Task-related CLI helpers."""

from __future__ import annotations

import json
import os

import httpx
import typer
from rich.panel import Panel

from skyvern._cli_bootstrap import CLOUD_URL_OPT_IN_MESSAGE, prepare_cli_runtime
from skyvern.client import Skyvern
from skyvern.utils.env_paths import EnvIntent

from .commands._output import output, output_error
from .console import console
from .core.api_key_errors import raise_for_rejected_api_key

tasks_app = typer.Typer(help="Manage Skyvern tasks and operations.")


@tasks_app.callback()
def tasks_callback(
    ctx: typer.Context,
    api_key: str | None = typer.Option(
        None,
        "--api-key",
        help="Skyvern API key",
        envvar="SKYVERN_API_KEY",
    ),
) -> None:
    """Store API key in Typer context."""
    ctx.ensure_object(dict)
    ctx.obj["api_key"] = api_key


def _get_client(api_key: str | None = None, *, action: str = "", json_mode: bool = False) -> Skyvern:
    """Instantiate a Skyvern SDK client using environment variables."""
    prepare_cli_runtime(intent=EnvIntent.CLOUD, uses_saved_key=not api_key)
    from skyvern.config import settings  # noqa: PLC0415

    key = api_key or os.getenv("SKYVERN_API_KEY") or settings.SKYVERN_API_KEY
    if key != "PLACEHOLDER" and not settings.is_skyvern_base_url_explicitly_configured:
        output_error(CLOUD_URL_OPT_IN_MESSAGE, action=action, json_mode=json_mode)
    return Skyvern(
        base_url=settings.SKYVERN_BASE_URL,
        api_key=key,
        httpx_client=httpx.Client(
            timeout=60, follow_redirects=True, event_hooks={"response": [raise_for_rejected_api_key]}
        ),
    )


def _list_workflow_tasks(client: Skyvern, run_id: str) -> list[dict]:
    """Return tasks for the given workflow run."""
    resp = client._client_wrapper.httpx_client.request(
        "api/v1/tasks",
        method="GET",
        params={"workflow_run_id": run_id, "page_size": 100, "page": 1},
    )
    resp.raise_for_status()
    return resp.json()


@tasks_app.command("list")
def list_tasks(
    ctx: typer.Context,
    workflow_run_id: str = typer.Option(..., "--workflow-run-id", "-r", help="Workflow run ID"),
    json_output: bool = typer.Option(False, "--json", help="Output as JSON."),
) -> None:
    """List tasks for a workflow run.

    Examples:
      skyvern tasks list --workflow-run-id wr_abc123
      skyvern tasks list --workflow-run-id wr_abc123 --json
    """
    client = _get_client(ctx.obj.get("api_key") if ctx.obj else None, action="tasks.list", json_mode=json_output)
    try:
        tasks = _list_workflow_tasks(client, workflow_run_id)
    except Exception as e:
        output_error(f"Failed to list tasks: {e}", action="tasks.list", json_mode=json_output)

    if json_output:
        output(tasks, action="tasks.list", json_mode=True)
    else:
        console.print(Panel(json.dumps(tasks, indent=2), border_style="cyan"))
