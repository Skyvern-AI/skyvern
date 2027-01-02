"""`skyvern assist "<request>"`: drive your own screen live with a computer-use model while you watch."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import click
import typer

from skyvern.assist.agent import (
    DEFAULT_EFFORT,
    DEFAULT_MAX_STEPS,
    DEFAULT_MODEL,
    Options,
    Provider,
    assist,
    pick_provider,
)
from skyvern.assist.helper import helper_command
from skyvern.assist.providers import PROVIDER_NAMES
from skyvern.assist.replay import replay_client
from skyvern.assist.serve import serve
from skyvern.cli.commands._tty import questions_off

assist_app = typer.Typer(help="Let a model use your own computer while you watch.", add_completion=False)


@assist_app.command()
def assist_command(
    request: str | None = typer.Argument(
        None, help='What to do, e.g. "Find the cheapest flight to Denver next Friday". Leave out with --voice.'
    ),
    voice: bool = typer.Option(
        False, "--voice", help="Say the request instead of typing it (macOS on-device speech, no API key)."
    ),
    helper: str | None = typer.Option(
        None, "--helper", envvar="SKYVERN_ASSIST_HELPER", help="Path to the skyvern-assist-helper binary."
    ),
    fake: bool = typer.Option(False, "--fake", help="Use a fake screen instead of the helper (any OS, for tests)."),
    fake_args: str = typer.Option(
        "", "--fake-args", help='Extra arguments for the fake helper, e.g. "--panel --events human_input@2".'
    ),
    provider: str | None = typer.Option(
        None,
        "--provider",
        envvar="SKYVERN_ASSIST_PROVIDER",
        help=f"One of {', '.join(PROVIDER_NAMES)}. Each reads its own key, such as OPENAI_API_KEY. azure and "
        "openai_compatible also need SKYVERN_ASSIST_BASE_URL. Default: anthropic or openrouter if its key is set, "
        "else skyvern.",
    ),
    model: str | None = typer.Option(
        None,
        "--model",
        envvar="SKYVERN_ASSIST_MODEL",
        help="Model id for the chosen provider. For skyvern: a name from Skyvern's model list, or skyvern-optimized.",
    ),
    max_steps: int = typer.Option(DEFAULT_MAX_STEPS, "--max-steps", help="Most model turns before giving up."),
    max_width: int | None = typer.Option(
        None, "--max-width", help="Width of the screenshots sent to the model. Default: fit in 1024x768."
    ),
    effort: str = typer.Option(
        DEFAULT_EFFORT, "--effort", help="Model effort: low, medium, high, xhigh or max (Anthropic). Lower is faster."
    ),
    auto_approve: bool = typer.Option(
        False,
        "--auto-approve/--no-auto-approve",
        envvar="SKYVERN_ASSIST_AUTO_APPROVE",
        help="Allow every action the model asks to confirm (send, delete, pay, sign in) without asking you. "
        "Starting a Skyvern run always asks, unless you picked the workflow yourself.",
    ),
    ui_tree: bool = typer.Option(
        True,
        "--ui-tree/--no-ui-tree",
        envvar="SKYVERN_ASSIST_UI_TREE",
        help="Read and operate apps through the accessibility tree with agent-desktop, falling back to screenshots. "
        "--no-ui-tree uses screenshots, mouse and keyboard only.",
    ),
    agent_desktop: str | None = typer.Option(
        None,
        "--agent-desktop",
        envvar="SKYVERN_ASSIST_AGENT_DESKTOP",
        help="Path to the agent-desktop binary. Default: the one on PATH.",
    ),
    keep_screenshots: bool = typer.Option(
        False, "--keep-screenshots", help="Send every screenshot on every turn instead of dropping old ones."
    ),
    helper_log: str | None = typer.Option(None, "--helper-log", help="Append the helper's stderr to this file."),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Send one model turn on the current screen, print what it would do, send no input."
    ),
    save_workflow: bool | None = typer.Option(
        None,
        "--save-workflow/--no-save-workflow",
        help="Save the run as a Skyvern workflow (created via the API when SKYVERN_API_KEY and SKYVERN_BASE_URL are "
        "set, else as YAML in ~/.skyvern-assist/workflows). Default: ask after a finished run.",
    ),
    replay: str | None = typer.Option(
        None, "--replay", help="Serve the model's replies from a file saved with --record-replies (no key needed)."
    ),
    record_replies: str | None = typer.Option(
        None,
        "--record-replies",
        help="Save every Anthropic reply of this run, with its timing and token use, to a JSON file for --replay.",
    ),
    session_log: bool = typer.Option(
        False, "--session-log/--no-session-log", help="Write a step log (no screenshots) to ~/.skyvern-assist/sessions."
    ),
    serve_mode: bool = typer.Option(
        False, "--serve", help="Stay running and take requests as JSON lines on stdin (the menu bar app uses this)."
    ),
) -> None:
    if serve_mode:
        if effort not in ("low", "medium", "high", "xhigh", "max"):
            typer.echo("--effort is one of low, medium, high, xhigh, max.", err=True)
            raise typer.Exit(2)
        serve(
            helper,
            Options(
                max_steps=max_steps,
                max_width=max_width,
                dry_run=dry_run,
                session_log=session_log,
                effort=effort,
                clear_old_screenshots=not keep_screenshots,
                ui_tree=ui_tree,
                agent_desktop=agent_desktop,
            ),
        )
        return
    if voice and request:
        typer.echo("Give a typed request or --voice, not both.", err=True)
        raise typer.Exit(2)
    if not voice and not request:
        typer.echo('Give a request, e.g. skyvern assist "...", or pass --voice to say it.', err=True)
        raise typer.Exit(2)
    chosen = Provider("anthropic", "replay", model or DEFAULT_MODEL) if replay else pick_provider(provider, model)
    if isinstance(chosen, str):
        typer.echo(chosen, err=True)
        raise typer.Exit(2)
    # The helper labels its panel with this.
    os.environ["SKYVERN_ASSIST_MODEL"] = chosen.model
    if record_replies and not chosen.messages_api:
        typer.echo("--record-replies works with the Skyvern and Anthropic providers only.", err=True)
        raise typer.Exit(2)
    if effort not in ("low", "medium", "high", "xhigh", "max"):
        typer.echo("--effort is one of low, medium, high, xhigh, max.", err=True)
        raise typer.Exit(2)
    if replay and not Path(replay).is_file():
        typer.echo(f"No replay file at {replay}.", err=True)
        raise typer.Exit(2)
    if not sys.stdout.isatty():
        # The menu bar app reads this output live.
        sys.stdout.reconfigure(line_buffering=True)  # type: ignore[union-attr]
    client = replay_client(replay) if replay else None
    agent_desktop_given = click.get_current_context().get_parameter_source("agent_desktop") is (
        click.core.ParameterSource.COMMANDLINE
    )
    if fake and not agent_desktop_given:
        # A fake screen with the real desktop's tree would let the model act on real apps. The app sets the
        # agent-desktop env var to the real binary, so only an explicit --agent-desktop counts here.
        ui_tree = False
    try:
        command = helper_command(helper, fake, fake_args.split())
    except ValueError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(2) from None
    log = open(helper_log, "a", encoding="utf-8") if helper_log else None  # noqa: SIM115
    try:
        outcome = asyncio.run(
            assist(
                request,
                command,
                chosen,
                Options(
                    max_steps=max_steps,
                    max_width=max_width,
                    dry_run=dry_run,
                    save_workflow=save_workflow,
                    session_log=session_log,
                    effort=effort,
                    clear_old_screenshots=not keep_screenshots,
                    record_replies=record_replies,
                    auto_approve=auto_approve,
                    ui_tree=ui_tree,
                    agent_desktop=agent_desktop,
                    questions=not questions_off(),
                ),
                helper_log=log,
                client=client,
            )
        )
    except KeyboardInterrupt:
        typer.echo("\nStopped.")
        raise typer.Exit(130) from None
    finally:
        if log is not None:
            log.close()
    typer.echo("")
    typer.echo({"done": "✅ ", "stopped": "⏹  "}.get(outcome.status, "❌ ") + outcome.message)
    if outcome.latency_summary:
        typer.echo(outcome.latency_summary)
    raise typer.Exit(0 if outcome.status == "done" else 1)


def assist_click_command() -> click.Command:
    command = typer.main.get_command(assist_app)
    command.name = "assist"
    return command
