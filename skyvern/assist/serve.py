"""`skyvern assist --serve`: the menu bar app's long-lived agent process, fed one JSON request per stdin line.

Requests: warm (the prompt opened), run (id, prompt, env, log), stop, and for the app's microphone during a run hearing
(text so far), say (a finished sentence) and mic (on, and a note when it can't listen). Events on stdout: ready, started,
ended, mic (the panel's mic was pressed) and unsaid (a sentence that came too late for the run).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import IO, Any

import httpx
import structlog
from anthropic import APIError, AsyncAnthropic

from skyvern.assist.agent import (
    NO_WORDS,
    STOP_WORDS,
    WAIT_WORDS,
    YES_WORDS,
    Control,
    Options,
    Outcome,
    Provider,
    anthropic_client,
    assist,
    pick_provider,
    plain_words,
    skyvern_model_url,
)
from skyvern.assist.helper import Helper, HelperError, HelperGone
from skyvern.assist.providers import CHAT_PROVIDERS
from skyvern.assist.session import private_folder

LOG = structlog.get_logger()

# A helper started when the prompt opens waits this long for its run, then exits.
STANDBY_SECONDS = 120.0
# Env keys the app may set per run; the previous run's values are removed so a changed setting takes effect.
RUN_ENV_PREFIXES = (
    "SKYVERN_ASSIST_",
    "ANTHROPIC_",
    "SKYVERN_API_KEY",
    "SKYVERN_BASE_URL",
    *(chat.key_env for chat in CHAT_PROVIDERS.values()),
)
WARM_SECONDS = 5.0
FILLER = STOP_WORDS | WAIT_WORDS | YES_WORDS | NO_WORDS
OPENROUTER_WARM_URL = "https://openrouter.ai/api/v1/key"


@dataclass
class Clients:
    """Model clients kept warm between runs, keyed by API key so a new key in Settings gets a new client."""

    anthropic: dict[tuple[str, str | None], AsyncAnthropic]
    http: httpx.AsyncClient

    def for_provider(self, provider: Provider) -> AsyncAnthropic:
        key = (provider.api_key, provider.base_url)
        if key not in self.anthropic:
            self.anthropic[key] = anthropic_client(provider.api_key, provider.base_url)
        return self.anthropic[key]

    async def warm(self, provider: Provider) -> None:
        """Open the TLS connection the first model request will use."""
        try:
            if provider.messages_api:
                client = self.for_provider(provider).with_options(timeout=WARM_SECONDS, max_retries=0)
                await client.models.list(limit=1)
            elif provider.name == "openrouter":
                await self.http.get(
                    OPENROUTER_WARM_URL, headers={"Authorization": f"Bearer {provider.api_key}"}, timeout=WARM_SECONDS
                )
            else:
                url = (
                    skyvern_model_url() + "/v1/models" if provider.name == "skyvern" else f"{provider.base_url}/models"
                )
                await self.http.get(url, headers=provider.chat_auth, timeout=WARM_SECONDS)
        except (APIError, httpx.HTTPError) as error:
            LOG.info("Assist warm-up request failed", provider=provider.name, error=str(error)[:200])


class Server:
    def __init__(
        self, helper_path: str | None, base_options: Options, proto: IO[str], log: Callable[[str], None]
    ) -> None:
        self.helper_path, self.base_options, self.proto, self.log = helper_path, base_options, proto, log
        limits = httpx.Limits(max_connections=20, max_keepalive_connections=10, keepalive_expiry=120.0)
        self.clients = Clients({}, httpx.AsyncClient(timeout=120.0, limits=limits))
        self.run_task: asyncio.Task[None] | None = None
        self.standby: Helper | None = None
        self.standby_since = 0.0
        self.helper_log: IO[str] | None = None
        self.applied_env: set[str] = set()
        self.warming: set[asyncio.Task[None]] = set()
        self.control: Control | None = None
        # The app's mic during this run; None until the app says it has one.
        self.mic: bool | None = None
        # Said while the run was still starting its helper.
        self.early: list[str] = []

    def send(self, **message: Any) -> None:
        self.proto.write(json.dumps(message) + "\n")
        self.proto.flush()

    def apply_env(self, env: dict[str, str]) -> None:
        for key in self.applied_env - env.keys():
            os.environ.pop(key, None)
        env = {key: value for key, value in env.items() if isinstance(value, str) and key.startswith(RUN_ENV_PREFIXES)}
        for key, value in env.items():
            os.environ[key] = value
        self.applied_env = set(env)

    def helper_command(self, standby: bool) -> list[str] | None:
        path = self.helper_path or os.environ.get("SKYVERN_ASSIST_HELPER")
        if not path:
            return None
        return [path, "--standby"] if standby else [path]

    def open_helper_log(self) -> IO[str]:
        if self.helper_log is None:
            self.helper_log = open(private_folder("logs") / "helper.log", "a", encoding="utf-8")  # noqa: SIM115
        return self.helper_log

    async def start_standby(self) -> None:
        if self.standby is not None and not self.standby.gone:
            self.standby_since = time.monotonic()
            return
        command = self.helper_command(standby=True)
        if command is None:
            return
        helper = Helper(command, lambda _message: None, self.open_helper_log())
        try:
            await helper.start()
        except OSError as error:
            self.log(f"standby helper did not start: {error}")
            return
        self.standby, self.standby_since = helper, time.monotonic()

    async def take_standby(self) -> Helper | None:
        helper, self.standby = self.standby, None
        if helper is None:
            return None
        # A helper that predates --standby exits at once with a usage error; the run then spawns a plain one.
        await asyncio.sleep(0)
        if helper.gone or helper.process is None or helper.process.returncode is not None:
            return None
        # Esc twice while the prompt was open reached the standby helper as a stop, which leaves it paused.
        try:
            await helper.request("resume")
        except (HelperError, HelperGone):
            await helper.close()
            return None
        return helper

    async def expire_standby(self) -> None:
        while True:
            await asyncio.sleep(10)
            if self.standby is not None and time.monotonic() - self.standby_since > STANDBY_SECONDS:
                helper, self.standby = self.standby, None
                await helper.close()

    def attach(self, control: Control) -> None:
        self.control = control
        control.on_mic = lambda: self.send(event="mic")
        if self.mic is not None:
            control.spawn("mic", on=self.mic)
        early, self.early = self.early, []
        for text in early:
            control.heard(text)

    def say(self, text: str) -> None:
        if self.run_task is None or self.run_task.done():
            self.send_unsaid([text])
        elif self.control is None:
            self.early.append(text)
        else:
            self.control.heard(text)

    def send_unsaid(self, said: list[str]) -> None:
        # The app leaves these in its prompt as the next request, which a late "okay" or "no" is not.
        requests = [text for text in said if plain_words(text) not in FILLER]
        if requests:
            self.send(event="unsaid", text=" ".join(requests))

    def set_mic(self, on: bool, note: str) -> None:
        self.mic = on
        if self.control is None:
            return
        self.control.spawn("mic", on=on)
        if note and not self.control.asking:
            self.control.status(note, self.control.panel_state())

    async def warm(self, env: dict[str, str]) -> None:
        if self.run_task is not None and not self.run_task.done():
            return
        self.apply_env(env)
        chosen = self.provider()
        if isinstance(chosen, str):
            await self.start_standby()
            return
        await asyncio.gather(self.start_standby(), self.clients.warm(chosen))

    def provider(self) -> Provider | str:
        chosen = pick_provider(os.environ.get("SKYVERN_ASSIST_PROVIDER"), os.environ.get("SKYVERN_ASSIST_MODEL"))
        if isinstance(chosen, Provider):
            # The helper labels its panel with this.
            os.environ["SKYVERN_ASSIST_MODEL"] = chosen.model
            self.applied_env.add("SKYVERN_ASSIST_MODEL")
        return chosen

    async def run(self, run_id: str, prompt: str, env: dict[str, str], log_path: str | None) -> None:
        out_file: IO[str] | None = None

        def out(text: str) -> None:
            if out_file is not None:
                out_file.write(text + "\n")
                out_file.flush()

        outcome = Outcome("error", "The run did not start.", "")
        starting: list[str] = []
        try:
            self.apply_env(env)
            out_file = open(log_path, "a", encoding="utf-8") if log_path else None  # noqa: SIM115, ASYNC230
            chosen = self.provider()
            if isinstance(chosen, str):
                outcome = Outcome("error", chosen, "")
                return
            command = self.helper_command(standby=False)
            if command is None:
                outcome = Outcome("error", "No helper: set SKYVERN_ASSIST_HELPER.", "")
                return
            helper = await self.take_standby()
            options = replace(
                self.base_options,
                interactive=False,
                save_workflow=False,
                on_starting=starting.append,
                on_control=self.attach,
                auto_approve=os.environ.get("SKYVERN_ASSIST_AUTO_APPROVE", "") in ("1", "true", "yes"),
                ui_tree=self.base_options.ui_tree
                and os.environ.get("SKYVERN_ASSIST_UI_TREE", "1") not in ("0", "false", "no"),
            )
            client = self.clients.for_provider(chosen) if chosen.messages_api else None
            outcome = await assist(
                prompt,
                command,
                chosen,
                options,
                helper_log=self.open_helper_log(),
                stdin=None,
                out=out,
                client=client,
                http=None if chosen.messages_api else self.clients.http,
                helper=helper,
            )
            if outcome.message.startswith("The model request failed") and chosen.messages_api:
                # A network drop can leave dead connections in the pool; the next run starts on a fresh client.
                stale = self.clients.anthropic.pop((chosen.api_key, chosen.base_url), None)
                if stale is not None:
                    await stale.close()
        except asyncio.CancelledError:
            outcome = Outcome("stopped", "Stopped.", "")
        except (HelperGone, HelperError, OSError, ValueError) as error:
            outcome = Outcome("error", str(error), "")
        except Exception as error:
            LOG.exception("Assist run failed", run_id=run_id)
            outcome = Outcome("error", f"The run failed ({type(error).__name__}).", "")
        finally:
            out("")
            out({"done": "✅ ", "stopped": "⏹  "}.get(outcome.status, "❌ ") + outcome.message)
            if outcome.latency_summary:
                out(outcome.latency_summary)
            if out_file is not None:
                out_file.close()
            # The app shows this even after Stop, which hides the message.
            notice = ""
            if starting and outcome.status != "error":
                notice = outcome.message if outcome.status == "done" else starting[-1]
            control, self.control, self.mic, self.early = self.control, None, None, []
            self.send(event="ended", id=run_id, status=outcome.status, message=outcome.message, notice=notice)
            if control is not None and outcome.status == "done":
                self.send_unsaid(control.corrections)

    async def serve(self) -> None:
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader(limit=1024 * 1024)
        await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
        expiry = asyncio.create_task(self.expire_standby())
        self.send(event="ready", pid=os.getpid())
        try:
            while line := await reader.readline():
                try:
                    request = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(request, dict):
                    continue
                op, env = request.get("op"), request.get("env") or {}
                if not isinstance(env, dict):
                    env = {}
                if op == "warm":
                    warming = asyncio.create_task(self.warm(env))
                    self.warming.add(warming)
                    warming.add_done_callback(self.warming.discard)
                elif op == "run":
                    run_id = str(request.get("id") or "")
                    if self.run_task is not None and not self.run_task.done():
                        self.send(event="ended", id=run_id, status="error", message="A run is already in progress.")
                        continue
                    self.send(event="started", id=run_id)
                    self.run_task = asyncio.create_task(
                        self.run(run_id, str(request.get("prompt") or ""), env, request.get("log"))
                    )
                elif op == "hearing" and self.control is not None:
                    self.control.hearing(str(request.get("text") or ""))
                elif op == "say" and (said := str(request.get("text") or "").strip()):
                    self.say(said)
                elif op == "mic":
                    self.set_mic(bool(request.get("on")), str(request.get("note") or ""))
                elif op == "stop" and self.run_task is not None and not self.run_task.done():
                    self.run_task.cancel()
        finally:
            expiry.cancel()
            if self.run_task is not None and not self.run_task.done():
                self.run_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await self.run_task
            if self.standby is not None:
                await self.standby.close()
            await self.clients.http.aclose()


def serve(helper_path: str | None, base_options: Options) -> None:
    # stdout is the app's protocol channel: anything else that prints (a library, a stray log line) goes to stderr.
    proto = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8", buffering=1)
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    server = Server(helper_path, base_options, proto, lambda text: print(text, file=sys.stderr, flush=True))
    asyncio.run(server.serve())
