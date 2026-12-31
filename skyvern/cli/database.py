import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

from dotenv import dotenv_values
from rich.panel import Panel
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.prompt import Confirm

from skyvern.utils.env_paths import BACKEND_ENV_BASENAMES, EnvIntent, resolve_backend_env_path

from .commands._output import output_error
from .commands._tty import own_env_values, questions_off
from .console import console
from .docs import DOCS_URL
from .llm_setup import DEFAULT_POSTGRES_DATABASE_STRING, update_or_add_env_var

# `.env.example` names the same database without the port.
_LOCAL_DATABASE_STRINGS = (DEFAULT_POSTGRES_DATABASE_STRING, "postgresql+psycopg://skyvern@localhost/skyvern")


def capture_setup_event(
    event_name: str,
    success: bool = True,
    error_type: str | None = None,
    error_message: str | None = None,
    extra_data: dict[str, Any] | None = None,
) -> None:
    from skyvern.analytics import capture_setup_event as _capture_setup_event  # noqa: PLC0415

    _capture_setup_event(event_name, success, error_type, error_message, extra_data)


def command_exists(command: str) -> bool:
    return shutil.which(command) is not None


def run_command(command: str, check: bool = True) -> tuple[Optional[str], Optional[int]]:
    try:
        result = subprocess.run(command, shell=True, check=check, capture_output=True, text=True)
        output = result.stdout.strip() or result.stderr.strip()
        return output, result.returncode
    except subprocess.CalledProcessError as e:
        stdout = (e.stdout or "").strip()
        stderr = (e.stderr or "").strip()
        console.print(f"[red]Error executing command: [bold]{command}[/bold][/red]", style="red")
        console.print(f"[red]Stderr: {stderr}[/red]", style="red")
        return stdout or stderr, e.returncode


def _subprocess_output(result: subprocess.CompletedProcess[str]) -> str:
    return "\n".join(part for part in ((result.stdout or "").strip(), (result.stderr or "").strip()) if part)


def _already_exists(result: subprocess.CompletedProcess[str]) -> bool:
    return "already exists" in _subprocess_output(result).lower()


def is_postgres_running() -> bool:
    if command_exists("pg_isready"):
        with console.status("[bold green]Checking PostgreSQL status...") as status:
            result, _ = run_command("pg_isready", check=False)
            if result is not None and "accepting connections" in result:
                status.stop()
                return True
            status.stop()
            return False
    return False


def _no_password_prompt(command: str) -> str:
    """PostgreSQL's commands ask for a password on the terminal themselves, unless they get --no-password."""
    return command.replace(" ", " --no-password ", 1) if questions_off() else command


def role_and_database_ready(user: str, dbname: str) -> bool:
    _, code = run_command(_no_password_prompt(f'psql {dbname} -U {user} -c "\\q"'), check=False)
    return code == 0


def _role_exists_via_catalog(user: str) -> bool:
    output, code = run_command(
        _no_password_prompt(f"psql postgres -tAc \"SELECT 1 FROM pg_roles WHERE rolname='{user}'\""),
        check=False,
    )
    return code == 0 and output is not None and "1" in output


def _database_exists_via_catalog(dbname: str) -> bool:
    output, code = run_command(
        _no_password_prompt(f"psql postgres -tAc \"SELECT 1 FROM pg_database WHERE datname='{dbname}'\""),
        check=False,
    )
    return code == 0 and output is not None and "1" in output


def create_database_and_user() -> None:
    console.print("🚀 [bold green]Creating database user and database...[/bold green]")

    if _role_exists_via_catalog("skyvern"):
        console.print("✅ [green]Role 'skyvern' already exists.[/green]")
    else:
        console.print("  Creating role 'skyvern'...")
        result = subprocess.run(
            _no_password_prompt("createuser skyvern").split(),
            check=False,
            capture_output=True,
            text=True,
            env={**os.environ, "LC_MESSAGES": "C"},
        )
        if result.returncode == 0:
            console.print("  ✅ [green]Role 'skyvern' created.[/green]")
        elif _already_exists(result):
            console.print("✅ [green]Role 'skyvern' already exists.[/green]")
        else:
            console.print(
                "[red]Failed to create role 'skyvern'. "
                "You may need to create it manually:[/red]\n"
                "  [bold]createuser skyvern[/bold]"
            )
            raise SystemExit(1)

    if _database_exists_via_catalog("skyvern"):
        console.print("✅ [green]Database 'skyvern' already exists.[/green]")
    else:
        console.print("  Creating database 'skyvern'...")
        result = subprocess.run(
            _no_password_prompt("createdb skyvern -O skyvern").split(),
            check=False,
            capture_output=True,
            text=True,
            env={**os.environ, "LC_MESSAGES": "C"},
        )
        if result.returncode == 0:
            console.print("  ✅ [green]Database 'skyvern' created.[/green]")
        elif _already_exists(result):
            console.print("✅ [green]Database 'skyvern' already exists.[/green]")
        else:
            console.print(
                "[red]Failed to create database 'skyvern'. "
                "You may need to create it manually:[/red]\n"
                "  [bold]createdb skyvern -O skyvern[/bold]"
            )
            raise SystemExit(1)

    console.print("✅ [bold green]Database and user are ready.[/bold green]")


def is_docker_running() -> bool:
    if not command_exists("docker"):
        return False
    _, code = run_command("docker info", check=False)
    return code == 0


def is_postgres_running_in_docker() -> bool:
    _, code = run_command("docker ps | grep -q postgresql-container", check=False)
    return code == 0


def is_postgres_container_exists() -> bool:
    _, code = run_command("docker ps -a | grep -q postgresql-container", check=False)
    return code == 0


def _notice_open_container() -> None:
    """Containers of older versions accept connections from other machines, and Docker cannot change a port in place."""
    try:
        addresses = subprocess.run(
            ["docker", "port", "postgresql-container", "5432"], check=False, capture_output=True, text=True, timeout=5
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return
    if "0.0.0.0" in addresses:
        console.print(
            "[yellow]Your database container accepts connections from other machines on your network. "
            "To limit it to this machine, see "
            f"{DOCS_URL}/developers/self-hosted/overview#older-database-containers[/yellow]",
            soft_wrap=True,
        )


def _stop_at_database_of_another_file(env_path: Path) -> None:
    """The migration reads these files too, and nobody is there to see which database it would change."""
    for basename in reversed(BACKEND_ENV_BASENAMES[1:]):
        other = env_path.with_name(basename)
        # The settings read a name in any letter case.
        values = {name.upper(): value for name, value in dotenv_values(other).items()}
        if database_string := values.get("DATABASE_STRING"):
            host = urlparse(database_string).hostname or "this computer"
            output_error(
                f"{other} names a database on {host}. It isn't used while questions are turned off.",
                hint=f"Pass the database with --database-string, or set DATABASE_STRING in {env_path}",
            )


def setup_postgresql(no_postgres: bool = False, *, env_path: Path | str | None = None) -> None:
    """Set up PostgreSQL database for Skyvern."""
    console.print(Panel("[bold cyan]PostgreSQL Setup[/bold cyan]", border_style="blue"))
    capture_setup_event("database-start")

    env_path = Path(env_path or resolve_backend_env_path(intent=EnvIntent.SERVER))
    own_database = own_env_values(env_path).get("DATABASE_STRING") if questions_off() else None
    if own_database:
        # Without this, the migration follows .env.staging and .env.prod before the chosen file.
        os.environ["DATABASE_STRING"] = own_database
    if own_database and own_database not in _LOCAL_DATABASE_STRINGS:
        console.print("✅ [green]Using the DATABASE_STRING from your environment or .env file.[/green]")
        capture_setup_event("database-complete", success=True, extra_data={"source": "existing"})
        return

    if command_exists("psql") and is_postgres_running():
        console.print("✨ [green]PostgreSQL is already running locally.[/green]")
        capture_setup_event("database-local-detected", success=True, extra_data={"source": "local"})
        if role_and_database_ready("skyvern", "skyvern"):
            console.print("✅ [green]Database and user exist.[/green]")
        else:
            create_database_and_user()
        update_or_add_env_var("DATABASE_STRING", DEFAULT_POSTGRES_DATABASE_STRING, env_path=env_path)
        capture_setup_event("database-complete", success=True, extra_data={"source": "local"})
        _notice_open_container()
        return

    if questions_off() and not own_database:
        _stop_at_database_of_another_file(env_path)

    if no_postgres:
        console.print("[yellow]Skipping PostgreSQL container setup as requested.[/yellow]")
        console.print(
            "[italic]If you plan to use Docker Compose, its Postgres service will start automatically.[/italic]"
        )
        capture_setup_event("database-skip", success=True, extra_data={"reason": "no_postgres_flag"})
        return

    if not is_docker_running():
        docker_installed = command_exists("docker")
        if docker_installed:
            error_msg = "Docker is installed but not running"
            console.print("[red]Docker is installed but the daemon is not running.[/red]")
            console.print(
                "[yellow]Please start Docker Desktop (or the Docker daemon) and re-run this command.[/yellow]"
            )
        else:
            error_msg = "Docker is not installed"
            console.print("[red]Docker is not installed.[/red]")
            console.print(
                "[yellow]Skyvern needs Docker to run PostgreSQL. Please either:[/yellow]\n"
                "  1. Install Docker: [link]https://docs.docker.com/get-docker/[/link]\n"
                "  2. Or provide your own Postgres via: [bold]skyvern init --database-string 'postgresql+psycopg://user:pass@host:5432/dbname'[/bold]"
            )
        capture_setup_event(
            "database-fail",
            success=False,
            error_type="docker_not_running",
            error_message=error_msg,
        )
        raise SystemExit(1)

    if is_postgres_running_in_docker():
        console.print("🐳 [green]PostgreSQL is already running in a Docker container.[/green]")
        capture_setup_event("database-docker-detected", success=True, extra_data={"source": "docker_existing"})
    else:
        if not no_postgres:
            start_postgres = Confirm.ask(
                "[yellow]No local Postgres detected. Start a disposable container now?[/yellow]\n"
                '[tip: choose "n" if you plan to run Skyvern via Docker Compose instead of `skyvern run server`]'
            )
            if not start_postgres:
                console.print("[yellow]Skipping PostgreSQL container setup.[/yellow]")
                console.print(
                    "[italic]If you plan to use Docker Compose, its Postgres service will start automatically.[/italic]"
                )
                capture_setup_event("database-skip", success=True, extra_data={"reason": "user_declined"})
                return

        console.print("🚀 [bold green]Attempting to install PostgreSQL via Docker...[/bold green]")
        if not is_postgres_container_exists():
            with console.status("[bold blue]Pulling and starting PostgreSQL container...[/bold blue]"):
                output, code = run_command(
                    "docker run --name postgresql-container "
                    "-e POSTGRES_HOST_AUTH_METHOD=trust -d -p 127.0.0.1:5432:5432 postgres:14",
                    check=False,
                )
                if code != 0:
                    if is_postgres_container_exists():
                        run_command("docker start postgresql-container", check=False)
                        console.print("✅ [green]Existing PostgreSQL container started.[/green]")
                    else:
                        capture_setup_event(
                            "database-container-fail",
                            success=False,
                            error_type="docker_run_error",
                            error_message=output or "Failed to start PostgreSQL container",
                        )
                        console.print(
                            "[red]Warning: Failed to start PostgreSQL container. Check Docker logs for details.[/red]"
                        )
                else:
                    console.print("✅ [green]PostgreSQL has been installed and started using Docker.[/green]")
        else:
            with console.status("[bold blue]Starting existing PostgreSQL container...[/bold blue]"):
                run_command("docker start postgresql-container")
            console.print("✅ [green]Existing PostgreSQL container started.[/green]")

        with Progress(
            SpinnerColumn(), TextColumn("[progress.description]{task.description}"), transient=True, console=console
        ) as progress:
            progress.add_task("[bold blue]Waiting for PostgreSQL to become ready...", total=None)
            time.sleep(20)

        console.print("✅ [green]PostgreSQL container ready.[/green]")

    with console.status("[bold green]Checking database user...[/bold green]"):
        _, code = run_command(
            'docker exec postgresql-container psql -U postgres -c "\\du" | grep -q skyvern', check=False
        )
        if code == 0:
            console.print("✅ [green]Database user exists.[/green]")
        else:
            console.print("🚀 [bold green]Creating database user...[/bold green]")
            result = subprocess.run(
                "docker exec postgresql-container createuser -U postgres skyvern",
                shell=True,
                capture_output=True,
                text=True,
            )
            if result.returncode != 0:
                if "already exists" in (result.stderr or ""):
                    console.print("✅ [green]Database user already exists.[/green]")
                else:
                    capture_setup_event(
                        "database-user-create-fail",
                        success=False,
                        error_type="createuser_error",
                        error_message=result.stderr.strip() or "Failed to create database user",
                    )
                    console.print("[red]Warning: Failed to create database user.[/red]")
            else:
                console.print("✅ [green]Database user created.[/green]")

    with console.status("[bold green]Checking database...[/bold green]"):
        _, code = run_command(
            'docker exec postgresql-container psql -U postgres -lqt | cut -d "|" -f 1 | grep -qw skyvern',
            check=False,
        )
        if code == 0:
            console.print("✅ [green]Database exists.[/green]")
        else:
            console.print("🚀 [bold green]Creating database...[/bold green]")
            result = subprocess.run(
                "docker exec postgresql-container createdb -U postgres skyvern -O skyvern",
                shell=True,
                capture_output=True,
                text=True,
            )
            if result.returncode != 0:
                if "already exists" in (result.stderr or ""):
                    console.print("✅ [green]Database already exists.[/green]")
                else:
                    capture_setup_event(
                        "database-create-fail",
                        success=False,
                        error_type="createdb_error",
                        error_message=result.stderr.strip() or "Failed to create database",
                    )
                    console.print("[red]Warning: Failed to create database.[/red]")
            else:
                console.print("✅ [green]Database and user created successfully.[/green]")

    update_or_add_env_var("DATABASE_STRING", DEFAULT_POSTGRES_DATABASE_STRING, env_path=env_path)
    capture_setup_event("database-complete", success=True, extra_data={"source": "docker"})
    _notice_open_container()
