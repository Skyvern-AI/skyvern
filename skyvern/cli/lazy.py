"""Lazy-loading infrastructure for the Skyvern CLI.

Provides ``LazyTyperGroup`` which defers sub-command module imports until a
command is actually *invoked*, keeping ``skyvern --help`` fast even when
heavy dependencies are installed.
"""

from __future__ import annotations

import importlib
from typing import Any

import click
import typer
import typer.core
import typer.main
from rich.markup import escape
from rich.panel import Panel

from skyvern.cli.console import console

# ---------------------------------------------------------------------------
# Module-level lazy command registry
# ---------------------------------------------------------------------------

_LAZY_COMMANDS: dict[str, tuple[str, str, str, str]] = {}
"""Mapping of command_name -> (module_path, attr_name, help_text, install_extra)."""


def register_lazy_command(
    name: str, module_path: str, attr_name: str, help_text: str, *, install_extra: str = "server"
) -> None:
    """Register a command/sub-app for deferred import.

    Parameters
    ----------
    name:
        The CLI sub-command name (e.g. ``"run"``).
    module_path:
        Dotted Python module path (e.g. ``"skyvern.cli.run_commands"``).
    attr_name:
        Attribute to import from *module_path* (e.g. ``"run_app"``).
    help_text:
        Short help shown in ``--help`` without importing the module.
    install_extra:
        Optional dependency extra required when the lazy import is unavailable.
    """
    _LAZY_COMMANDS[name] = (module_path, attr_name, help_text, install_extra)


def _resolve_lazy_command(name: str) -> click.BaseCommand:
    """Import the module and resolve the Typer app (or Click command) for *name*."""
    module_path, attr_name, _help, _install_extra = _LAZY_COMMANDS[name]
    mod = importlib.import_module(module_path)
    obj = getattr(mod, attr_name)

    if isinstance(obj, typer.Typer):
        group = typer.main.get_group(obj)
        group.name = name
        return group

    if callable(obj):
        # For factory functions that return a Typer app
        result = obj()
        if isinstance(result, typer.Typer):
            group = typer.main.get_group(result)
            group.name = name
            return group
        if isinstance(result, click.BaseCommand):
            return result
        raise TypeError(f"Factory '{name}' returned unsupported type: {type(result)}")

    if isinstance(obj, click.BaseCommand):
        return obj

    raise TypeError(f"Lazy command '{name}' resolved to unsupported type: {type(obj)}")


# ---------------------------------------------------------------------------
# Placeholder click.Command used for --help rendering
# ---------------------------------------------------------------------------


class _LazyPlaceholder(click.Command):
    """Show registered help for an unavailable command, and how to install it or why its import fails."""

    def __init__(self, name: str, help_text: str, install_extra: str, import_error: str = "") -> None:
        self.install_extra = install_extra
        self.install_command = f'pip install "skyvern[{install_extra}]"'
        self.import_error = import_error
        not_installed = "" if import_error else f" Not installed yet: {escape(self.install_command)}"
        super().__init__(
            name=name,
            help=help_text,
            short_help=f"{help_text}{not_installed}",
            context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
        )

    def get_help(self, ctx: click.Context) -> str:
        if self.import_error:
            return f"These commands can't start:\n\n  {self.import_error}"
        return f"These commands aren't installed yet. Run:\n\n  {self.install_command}\n\nThen run your command again."

    def get_short_help_str(self, limit: int = 150) -> str:
        return self.help or ""

    def invoke(self, ctx: click.Context) -> Any:
        try:
            real = _resolve_lazy_command(self.name or "")
        except ImportError as exc:
            if self.import_error or "--json" in ctx.args:
                from skyvern.cli.commands._output import output_error  # noqa: PLC0415

                output_error(str(exc), json_mode="--json" in ctx.args, exc=exc, install_extra=self.install_extra)
            _handle_missing_dep(exc, install_extra=self.install_extra)
            raise  # unreachable — _handle_missing_dep raises typer.Exit, but satisfies linters
        return real.invoke(ctx)


# ---------------------------------------------------------------------------
# Click-version-robust group base
# ---------------------------------------------------------------------------


class SkyvernTyperGroup(typer.core.TyperGroup):
    """TyperGroup that prints help and exits 0 when invoked with no subcommand.

    Click 8.2 changed ``no_args_is_help`` to raise ``NoArgsIsHelpError`` (a
    ``UsageError``, exit code 2) instead of echoing help and exiting 0 as click
    <8.2 did. Re-implementing the pre-8.2 branch here keeps ``skyvern <group>``
    exiting 0 regardless of the installed click version.
    """

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        if not args and self.no_args_is_help and not ctx.resilient_parsing:
            click.echo(ctx.get_help(), color=ctx.color)
            ctx.exit()
        return super().parse_args(ctx, args)


# ---------------------------------------------------------------------------
# LazyTyperGroup
# ---------------------------------------------------------------------------


class LazyTyperGroup(SkyvernTyperGroup):
    """A TyperGroup subclass that includes lazily-registered commands.

    Commands registered via :func:`register_lazy_command` appear in
    ``list_commands`` and ``--help`` output but are not imported until a
    user actually *invokes* them.
    """

    def list_commands(self, ctx: click.Context) -> list[str]:
        # Eagerly-added commands first (preserves insertion order), then lazy.
        eager = list(self.commands)
        lazy = [n for n in _LAZY_COMMANDS if n not in self.commands]
        return eager + lazy

    def get_command(self, ctx: click.Context, cmd_name: str) -> click.BaseCommand | None:
        # Prefer eagerly-registered commands.
        if cmd_name in self.commands:
            return self.commands[cmd_name]

        if cmd_name in _LAZY_COMMANDS:
            try:
                resolved = _resolve_lazy_command(cmd_name)
                # Cache so subsequent calls are fast.
                self.commands[cmd_name] = resolved
                return resolved
            except ImportError as exc:
                # Missing dep — return placeholder so --help doesn't crash.
                from skyvern.cli.commands._output import _missing_module_name  # noqa: PLC0415

                _, _, help_text, install_extra = _LAZY_COMMANDS[cmd_name]
                import_error = "" if _missing_module_name(exc) else str(exc)
                return _LazyPlaceholder(cmd_name, help_text, install_extra, import_error)

        return None

    def invoke(self, ctx: click.Context) -> Any:
        args = ctx.args
        try:
            return super().invoke(ctx)
        except ImportError as exc:
            from skyvern.cli.commands._output import _missing_module_name, output_error  # noqa: PLC0415

            if _missing_module_name(exc) is None:
                raise
            output_error(str(exc), json_mode="--json" in args, exc=exc)

    def format_commands(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        """Render all commands (eager + lazy) using pre-registered help text."""
        commands: list[tuple[str, click.BaseCommand]] = []

        for name in self.list_commands(ctx):
            if name in self.commands:
                cmd = self.commands[name]
                if cmd.hidden:
                    continue
                commands.append((name, cmd))
            elif name in _LAZY_COMMANDS:
                _, _, help_text, install_extra = _LAZY_COMMANDS[name]
                commands.append((name, _LazyPlaceholder(name, help_text, install_extra)))

        if not commands:
            return

        limit = formatter.width - 6 - max(len(n) for n, _ in commands)
        rows: list[tuple[str, str]] = []
        for name, cmd in commands:
            short_help = cmd.get_short_help_str(limit=limit)
            rows.append((name, short_help))

        if rows:
            with formatter.section("Commands"):
                formatter.write_dl(rows)


# ---------------------------------------------------------------------------
# Missing-dep helper
# ---------------------------------------------------------------------------


def _handle_missing_dep(exc: ImportError, *, install_extra: str = "server") -> None:
    """Show a user-friendly error when a required dependency is missing."""
    dep_name = exc.name or str(exc)
    install_cmd = escape(f'pip install "skyvern[{install_extra}]"')
    console.print(
        Panel(
            f"[bold red]This command requires a dependency that is not installed.[/bold red]\n\n"
            f"Missing: [yellow]{dep_name}[/yellow]\n"
            f"Run: [green]{install_cmd}[/green]",
            title="Missing Dependency",
            border_style="red",
        )
    )
    raise typer.Exit(code=1)
