from __future__ import annotations

import asyncio
import os
import pathlib
import re
import tempfile
from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING, Any

import httpx
import structlog
from dotenv import dotenv_values, load_dotenv

from skyvern.client import AsyncSkyvern, BrowserSessionResponse, SkyvernEnvironment
from skyvern.client.core import RequestOptions
from skyvern.client.types.bot_protection import BotProtection
from skyvern.client.types.browser_settings import BrowserSettings
from skyvern.client.types.extensions import Extensions
from skyvern.client.types.persistent_browser_type import PersistentBrowserType
from skyvern.client.types.task_run_response import TaskRunResponse
from skyvern.client.types.workflow_run_response import WorkflowRunResponse
from skyvern.library.constants import DEFAULT_AGENT_HEARTBEAT_INTERVAL, DEFAULT_AGENT_TIMEOUT, DEFAULT_CDP_PORT
from skyvern.schemas.credential_type import CredentialType
from skyvern.schemas.proxy_location import ProxyLocationInput, proxy_location_to_request
from skyvern.schemas.run_enums import RunEngine, RunStatus
from skyvern.utils.env_paths import EnvIntent, backend_env_path_candidates
from skyvern.webeye.cdp_credentials import session_router_session_id, session_router_url_without_credentials

LOG = structlog.get_logger()
_DEVTOOLS_ACTIVE_PORT_TIMEOUT_SECONDS = 2.0

if TYPE_CHECKING:
    from playwright.async_api import Browser, Playwright

    from skyvern.browser_extension.runtime import BrowserExtensionRuntime
    from skyvern.library.skyvern_browser import SkyvernBrowser
    from skyvern.schemas.llm import LLMConfig, LLMRouterConfig


async def _read_devtools_active_port(user_data_dir: pathlib.Path) -> int:
    active_port_file = user_data_dir / "DevToolsActivePort"
    deadline = asyncio.get_running_loop().time() + _DEVTOOLS_ACTIVE_PORT_TIMEOUT_SECONDS
    last_error: OSError | ValueError | IndexError | None = None
    while asyncio.get_running_loop().time() < deadline:
        try:
            port = int(active_port_file.read_text().splitlines()[0])
            if not 1 <= port <= 65535:
                raise ValueError(f"invalid CDP port: {port}")
            return port
        except (OSError, ValueError, IndexError) as exc:
            last_error = exc
            await asyncio.sleep(0.01)
    raise RuntimeError(f"Chromium did not publish a valid CDP port in {active_port_file}") from last_error


async def _hand_downloads_back_to_browser(browser: Browser, browser_session_id: str) -> None:
    # connect_over_cdp points every download in the session at this client's temp dir, where the session never sees
    # them; "default" hands them back to the browser's own download directory. Never detached: Chromium reverts the
    # binding when the CDP session that set it detaches.
    try:
        cdp_session = await browser.new_browser_cdp_session()
        await cdp_session.send("Browser.setDownloadBehavior", {"behavior": "default", "eventsEnabled": True})
    except Exception:
        LOG.warning(
            "Could not hand downloads back to the browser session; files downloaded in it may not be captured",
            browser_session_id=browser_session_id,
            exc_info=True,
        )


async def _drop_cdp_connection(browser: Browser) -> None:
    """Drop our CDP connection to a browser we attached to but could not finish setting up.

    Only closes this connection; the remote browser and its cloud session keep running. An
    abandoned CDP client stays attached and keeps buffering the browser's events, which makes
    every later attach to it slower.
    """
    try:
        await browser.close()
    except Exception:
        LOG.warning("Could not drop the CDP connection for a failed browser attach", exc_info=True)


def _get_browser_session_url(browser_session: BrowserSessionResponse) -> str:
    """Return the app URL for a browser session, using the server-provided URL when available."""
    if browser_session.app_url:
        return browser_session.app_url
    return f"https://app.skyvern.com/browser-session/{browser_session.browser_session_id}"


def _find_api_key(base_url: str | None) -> tuple[str | None, str | None]:
    """Return the API key for a client that was given none, and the address it goes to, or None and the error.

    A key that is saved with a SKYVERN_BASE_URL belongs to that server, so it is never sent to another one.
    """
    wanted = base_url or os.environ.get("SKYVERN_BASE_URL")
    skipped = None
    for place in _api_key_places():
        # httpx puts the whole key into its error if the key holds a line break or an invisible character.
        api_key = re.sub(r"[^!-~]", "", place.get("SKYVERN_API_KEY") or "")
        address = place.get("SKYVERN_BASE_URL") or None
        if api_key and (not wanted or not address or address.rstrip("/") == wanted.rstrip("/")):
            return api_key, wanted or address
        if api_key:
            skipped = skipped or address
    if wanted and skipped:
        return None, _wrong_server_error(skipped, wanted, in_code=bool(base_url))
    return None, (
        "No Skyvern API key found. Run `skyvern login`, or set SKYVERN_API_KEY. "
        "You get a key at https://app.skyvern.com/settings/api-keys"
    )


def _api_key_places() -> Iterator[Mapping[str, str | None]]:
    yield os.environ
    for path in backend_env_path_candidates(intent=EnvIntent.CLOUD):
        try:
            values = dotenv_values(path, encoding="utf-8-sig")
        except (OSError, UnicodeError):
            continue
        yield values


def _wrong_server_error(saved: str, wanted: str, *, in_code: bool) -> str:
    key_server, server = _address_without_login(saved), _address_without_login(wanted)
    if in_code:
        repair = f"Pass a key for {server or 'that server'} with `api_key=`"
        other_repair = f'use `base_url="{saved}"`'
    else:
        # `api_key=` would not help here: with a key in the code, the SDK does not read SKYVERN_BASE_URL.
        repair = f"Set SKYVERN_API_KEY to a key for {server or 'that server'}"
        other_repair = f"set SKYVERN_BASE_URL to {saved}"
    # Only the address exactly as it was saved finds the key again.
    if key_server == saved:
        repair += f", or {other_repair}"
    unnamed = "an address without http://"
    return (
        f"Your saved Skyvern API key is for {key_server or unnamed}, "
        f"but this program calls {server or (unnamed if key_server else 'another one')}. {repair}."
    )


def _address_without_login(address: str) -> str:
    # Without http:// in front, it could be a key that was saved as the address by mistake.
    # An `@` after the first `/` can belong to the path, or to a login with a `/` in its password.
    parts = re.match(r"(https?://)(?:[^/?#]*@)?((?!.*@)[\w.:/%~\[\]-]*)?", address, re.DOTALL | re.IGNORECASE)
    return parts[1] + (parts[2] or "...") if parts else ""


class Skyvern(AsyncSkyvern):
    """Main entry point for the Skyvern SDK.

    This class provides methods to launch and connect to browsers (both local and cloud-hosted),
    and access the Skyvern API client for task and workflow management. It combines browser
    automation capabilities with AI-powered task execution.

    Example:
        ```python

        # Remote mode: Connect to Skyvern Cloud. The key comes from `skyvern login` or SKYVERN_API_KEY.
        skyvern = Skyvern()

        # Or give the key in the code:
        skyvern = Skyvern(api_key="your-api-key")

        # Local/embedded mode (run `skyvern quickstart` first):
        skyvern = Skyvern.local()

        # Launch a local browser (works only in local environment)
        browser = await skyvern.launch_local_browser(headless=False)
        page = await browser.get_working_page()

        # Or use a cloud browser (works only in cloud environment)
        browser = await skyvern.use_cloud_browser()
        page = await browser.get_working_page()

        # Execute AI-powered tasks
        await page.agent.run_task("Fill out the form and submit it")
        ```

    You can also mix AI-powered tasks with direct browser control in the same session:
        ```python

        # Create credentials via API
        credential = await skyvern.create_credential(
            name="my_user",
            credential_type="password",
            credential=NonEmptyPasswordCredential(username="user@example.com", password="my_password"),
        )

        # Get a browser page
        browser = await skyvern.launch_cloud_browser()
        page = await browser.get_working_page()

        # Navigate manually
        await page.goto("https://example.com")

        # Use AI to handle login
        await page.agent.login(
            credential_type=CredentialType.skyvern,
            credential_id=credential.credential_id,
        )

        # Continue with manual browser control
        await page.click("#invoices-button")
        await page.fill("#search", "my invoice")
        await page.screenshot(path="screenshot.png", full_page=True)
        ```
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        environment: SkyvernEnvironment | None = None,
        base_url: str | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
        follow_redirects: bool | None = True,
        httpx_client: httpx.AsyncClient | None = None,
    ) -> None:
        """Remote mode: Connect to Skyvern Cloud or self-hosted instance.

        Args:
            api_key: Your Skyvern API key. Get one at https://app.skyvern.com/settings/api-keys.
                If omitted, the SDK looks for SKYVERN_API_KEY in the environment, then in ./.skyvern/.env,
                ~/.skyvern/.env (where `skyvern login` saves it), and ./.env. A key with a SKYVERN_BASE_URL
                beside it only goes to that server. A key without one goes to Skyvern Cloud, unless you name
                another server.
            environment: The Skyvern environment to connect to. Defaults to SkyvernEnvironment.CLOUD.
                If api_key, environment, and base_url are all omitted, the SDK calls the SKYVERN_BASE_URL
                that is set or saved with the key, if there is one.
            base_url: Override the base URL for the Skyvern API. If not provided, uses the default URL for
                the specified environment.
            headers: Additional headers to send with every API request.
            timeout: Timeout in seconds for API requests. If not provided, uses the default timeout.
            follow_redirects: Whether to automatically follow HTTP redirects. Defaults to True.
            httpx_client: Custom httpx AsyncClient for making API requests.
                If not provided, a default client will be created.
        """
        if api_key is None:
            api_key, address_or_error = _find_api_key(base_url or (environment.value if environment else None))
            if api_key is None:
                raise ValueError(address_or_error)
            base_url = address_or_error
        environment = environment or SkyvernEnvironment.CLOUD
        super().__init__(
            base_url=base_url,
            environment=environment,
            api_key=api_key,
            headers=headers,
            timeout=timeout,
            follow_redirects=follow_redirects,
            httpx_client=httpx_client,
        )

        self._environment = environment
        self._api_key: str | None = api_key
        self._playwright: Playwright | None = None
        self._embedded_client: httpx.AsyncClient | None = None

    @classmethod
    def local(
        cls,
        *,
        llm_config: LLMRouterConfig | LLMConfig | None = None,
        settings: dict[str, Any] | None = None,
        use_in_memory_db: bool | None = None,
    ) -> Skyvern:
        """Local/embedded mode: Run Skyvern locally in-process.

        Args:
            llm_config: Optional custom LLM configuration (LLMConfig or LLMRouterConfig).
                If provided, this will be registered as "CUSTOM_LLM" and used as the primary LLM,
                overriding the LLM_KEY setting from your .env file.
                If not provided, uses the LLM configured via LLM_KEY in your .env file.

                Example 1 - Zero-config (simplest, recommended):
                    ```python
                    from skyvern import Skyvern

                    # Auto-detects: uses .env/Postgres if configured, else in-memory SQLite.
                    skyvern = Skyvern.local()
                    ```

                Example 2 - Force in-memory SQLite (no .env needed):
                    ```python
                    from skyvern import Skyvern

                    skyvern = Skyvern.local(use_in_memory_db=True)
                    ```

                Example 3 - Force persistent mode:
                    ```python
                    from skyvern import Skyvern

                    # Works with env vars, .env, or explicit settings overrides.
                    skyvern = Skyvern.local(
                        use_in_memory_db=False,
                        settings={
                            "DATABASE_STRING": "postgresql+psycopg://skyvern@localhost/skyvern",
                            "SKYVERN_API_KEY": "sk-...",
                        },
                    )
                    ```

                Example 4 - Custom LLM with environment variables:
                    ```python
                    from skyvern import Skyvern
                    from skyvern.schemas.llm import LLMConfig

                    # Assumes OPENAI_API_KEY is set in your environment
                    skyvern = Skyvern.local(
                        llm_config=LLMConfig(
                            model_name="gpt-4o",
                            required_env_vars=["OPENAI_API_KEY"],
                            supports_vision=True,
                            add_assistant_prefix=False,
                        )
                    )
                    ```
            settings: Optional dictionary of Skyvern settings to override.
                These override the corresponding settings from your .env file.
                Example: {"MAX_STEPS_PER_RUN": 100, "BROWSER_TYPE": "chromium-headful"}
            use_in_memory_db: Controls the database backend for embedded mode.

                - None (default): Auto-detect. If DATABASE_STRING is set in env, .env,
                  or settings overrides, use persistent mode (Postgres). Otherwise use
                  in-memory SQLite for zero-config operation.
                - True: Force in-memory SQLite. No .env or Postgres required.
                - False: Force persistent mode. Requires DATABASE_STRING and
                  SKYVERN_API_KEY from env, .env, or settings overrides.

                In-memory mode supports:
                - run_task(), extract(), click(), navigate() — full browser automation
                - Workflow CRUD (create, list, search, get, run)
                - Artifacts saved to local temp directory (file:// URIs)
                - Any LLM provider supported by litellm

                Not supported in in-memory mode (requires Skyvern Cloud or Postgres):
                - Workflow scheduling (requires persistent database)
                - Cloud browser sessions (requires S3/Azure storage)
                - Rate limiting (cloud-only)
                - Multi-worker / multi-process execution (requires Temporal)

                Requirements: LLM API key and Playwright
                (pip install playwright && playwright install chromium).

        Returns:
            Skyvern: A Skyvern instance running in local/embedded mode.
        """
        from dotenv import dotenv_values  # noqa: PLC0415

        try:
            from skyvern.library.embedded_server_factory import create_embedded_server  # noqa: PLC0415
        except ImportError as exc:
            from skyvern.exceptions import raise_local_extra_required  # noqa: PLC0415

            raise_local_extra_required("Skyvern.local()", exc)

        from skyvern.utils.env_paths import resolve_backend_env_path  # noqa: PLC0415

        # Auto-detect mode when use_in_memory_db is not explicitly set.
        # If DATABASE_STRING is configured anywhere, honor it (persistent mode).
        # Otherwise fall back to zero-config in-memory SQLite.
        if use_in_memory_db is None:
            env_path = resolve_backend_env_path()
            dotenv_config = dotenv_values(env_path) if env_path.exists() else {}
            settings_overrides = settings or {}
            explicit_db = (
                settings_overrides.get("DATABASE_STRING")
                or os.environ.get("DATABASE_STRING")
                or dotenv_config.get("DATABASE_STRING")
            )
            use_in_memory_db = not bool(explicit_db)

        if not use_in_memory_db:
            env_path = resolve_backend_env_path()
            if env_path.exists():
                load_dotenv(env_path)

            settings_overrides = settings or {}
            api_key = settings_overrides.get("SKYVERN_API_KEY") or os.getenv("SKYVERN_API_KEY")
            if not api_key:
                raise ValueError(
                    "Persistent local mode requires SKYVERN_API_KEY. "
                    "Set it in env/.env, pass settings={'SKYVERN_API_KEY': ...}, "
                    "or use use_in_memory_db=True for ephemeral SQLite."
                )

        obj = cls.__new__(cls)

        embedded_client = create_embedded_server(
            llm_config=llm_config,
            settings_overrides=settings,
            use_in_memory_db=use_in_memory_db,
        )

        AsyncSkyvern.__init__(
            obj,
            environment=SkyvernEnvironment.LOCAL,
            httpx_client=embedded_client,
        )

        obj._environment = SkyvernEnvironment.LOCAL
        obj._api_key = None
        obj._playwright = None
        obj._embedded_client = embedded_client

        return obj

    @property
    def environment(self) -> SkyvernEnvironment | None:
        """Get the current Skyvern environment (CLOUD, STAGING, LOCAL, or None for embedded mode)."""
        return self._environment

    async def run_task(
        self,
        prompt: str,
        engine: RunEngine = RunEngine.skyvern_v1,
        model: dict[str, Any] | None = None,
        url: str | None = None,
        webhook_url: str | None = None,
        totp_identifier: str | None = None,
        totp_url: str | None = None,
        title: str | None = None,
        error_code_mapping: dict[str, str] | None = None,
        data_extraction_schema: dict[str, Any] | str | None = None,
        proxy_location: ProxyLocationInput = None,
        max_steps: int | None = None,
        wait_for_completion: bool = False,
        timeout: float = DEFAULT_AGENT_TIMEOUT,
        browser_session_id: str | None = None,
        user_agent: str | None = None,
        extra_http_headers: dict[str, str] | None = None,
        publish_workflow: bool = False,
        include_action_history_in_verification: bool | None = None,
        max_screenshot_scrolls: int | None = None,
        browser_address: str | None = None,
        request_options: RequestOptions | None = None,
        *,
        browser_profile_id: str | None = None,
        start_fresh_browser: bool = False,
        file_ids: list[str] | None = None,
    ) -> TaskRunResponse:
        task_run = await super().run_task(
            prompt=prompt,
            engine=engine,
            model=model,
            url=url,
            webhook_url=webhook_url,
            totp_identifier=totp_identifier,
            totp_url=totp_url,
            title=title,
            error_code_mapping=error_code_mapping,
            data_extraction_schema=data_extraction_schema,
            proxy_location=proxy_location_to_request(proxy_location),
            max_steps=max_steps,
            browser_session_id=browser_session_id,
            browser_profile_id=browser_profile_id,
            start_fresh_browser=start_fresh_browser,
            user_agent=user_agent,
            extra_http_headers=extra_http_headers,
            publish_workflow=publish_workflow,
            include_action_history_in_verification=include_action_history_in_verification,
            max_screenshot_scrolls=max_screenshot_scrolls,
            browser_address=browser_address,
            file_ids=file_ids,
            request_options=request_options,
        )

        if wait_for_completion:
            async with asyncio.timeout(timeout):
                while True:
                    task_run = await super().get_run(task_run.run_id)
                    if RunStatus(task_run.status).is_final():
                        break
                    await asyncio.sleep(DEFAULT_AGENT_HEARTBEAT_INTERVAL)
        return TaskRunResponse.model_validate(task_run.model_dump())

    async def run_workflow(
        self,
        workflow_id: str,
        parameters: dict[str, Any] | None = None,
        template: bool | None = None,
        title: str | None = None,
        proxy_location: ProxyLocationInput = None,
        webhook_url: str | None = None,
        totp_url: str | None = None,
        totp_identifier: str | None = None,
        browser_session_id: str | None = None,
        max_steps_override: int | None = None,
        user_agent: str | None = None,
        browser_profile_id: str | None = None,
        max_screenshot_scrolls: int | None = None,
        max_elapsed_time_minutes: int | None = None,
        extra_http_headers: dict[str, str] | None = None,
        browser_address: str | None = None,
        ai_fallback: bool | None = None,
        run_with: str | None = None,
        run_metadata: dict[str, str] | None = None,
        wait_for_completion: bool = False,
        timeout: float = DEFAULT_AGENT_TIMEOUT,
        request_options: RequestOptions | None = None,
        *,
        reuse_browser_session: bool | None = None,
        start_fresh_browser: bool = False,
        browser_type: str | None = None,
        file_ids: list[str] | None = None,
    ) -> WorkflowRunResponse:
        workflow_run = await super().run_workflow(
            agent_id=workflow_id,
            parameters=parameters,
            template=template,
            title=title,
            proxy_location=proxy_location_to_request(proxy_location),
            webhook_url=webhook_url,
            totp_url=totp_url,
            totp_identifier=totp_identifier,
            browser_session_id=browser_session_id,
            reuse_browser_session=reuse_browser_session,
            max_steps_override=max_steps_override,
            user_agent=user_agent,
            browser_profile_id=browser_profile_id,
            start_fresh_browser=start_fresh_browser,
            max_screenshot_scrolls=max_screenshot_scrolls,
            max_elapsed_time_minutes=max_elapsed_time_minutes,
            extra_http_headers=extra_http_headers,
            browser_address=browser_address,
            ai_fallback=ai_fallback,
            run_with=run_with,
            browser_type=browser_type,
            run_metadata=run_metadata,
            file_ids=file_ids,
            request_options=request_options,
        )
        if wait_for_completion:
            async with asyncio.timeout(timeout):
                while True:
                    workflow_run = await super().get_run(workflow_run.run_id)
                    if RunStatus(workflow_run.status).is_final() and not getattr(workflow_run, "retry_pending", False):
                        break
                    await asyncio.sleep(DEFAULT_AGENT_HEARTBEAT_INTERVAL)
        return WorkflowRunResponse.model_validate(workflow_run.model_dump())

    async def login(
        self,
        credential_type: CredentialType,
        *,
        url: str | None = None,
        credential_id: str | None = None,
        bitwarden_collection_id: str | None = None,
        bitwarden_item_id: str | None = None,
        onepassword_vault_id: str | None = None,
        onepassword_item_id: str | None = None,
        onepassword_totp_field_name: str | None = None,
        prompt: str | None = None,
        webhook_url: str | None = None,
        proxy_location: ProxyLocationInput = None,
        totp_identifier: str | None = None,
        totp_url: str | None = None,
        browser_session_id: str | None = None,
        start_fresh_browser: bool = False,
        browser_address: str | None = None,
        extra_http_headers: dict[str, str] | None = None,
        max_screenshot_scrolling_times: int | None = None,
        azure_vault_name: str | None = None,
        azure_vault_username_key: str | None = None,
        azure_vault_password_key: str | None = None,
        azure_vault_totp_secret_key: str | None = None,
        wait_for_completion: bool = False,
        timeout: float = DEFAULT_AGENT_TIMEOUT,
        request_options: RequestOptions | None = None,
    ) -> WorkflowRunResponse:
        workflow_run = await super().login(
            credential_type=credential_type,
            url=url,
            credential_id=credential_id,
            bitwarden_collection_id=bitwarden_collection_id,
            bitwarden_item_id=bitwarden_item_id,
            onepassword_vault_id=onepassword_vault_id,
            onepassword_item_id=onepassword_item_id,
            onepassword_totp_field_name=onepassword_totp_field_name,
            prompt=prompt,
            webhook_url=webhook_url,
            proxy_location=proxy_location_to_request(proxy_location),
            totp_identifier=totp_identifier,
            totp_url=totp_url,
            browser_session_id=browser_session_id,
            start_fresh_browser=start_fresh_browser,
            browser_address=browser_address,
            extra_http_headers=extra_http_headers,
            max_screenshot_scrolling_times=max_screenshot_scrolling_times,
            azure_vault_name=azure_vault_name,
            azure_vault_username_key=azure_vault_username_key,
            azure_vault_password_key=azure_vault_password_key,
            azure_vault_totp_secret_key=azure_vault_totp_secret_key,
            request_options=request_options,
        )
        if wait_for_completion:
            async with asyncio.timeout(timeout):
                while True:
                    workflow_run = await super().get_run(workflow_run.run_id)
                    if RunStatus(workflow_run.status).is_final() and not getattr(workflow_run, "retry_pending", False):
                        break
                    await asyncio.sleep(DEFAULT_AGENT_HEARTBEAT_INTERVAL)
        return WorkflowRunResponse.model_validate(workflow_run.model_dump())

    async def launch_local_browser(
        self,
        *,
        headless: bool = False,
        port: int | None = None,
        args: list[str] | None = None,
        user_data_dir: str | None = None,
    ) -> SkyvernBrowser:
        """Launch a new local Chromium browser with Chrome DevTools Protocol (CDP) enabled.

        This method launches a browser on your local machine with remote debugging enabled,
        allowing Skyvern to control it via CDP. Useful for development and debugging.

        Args:
            headless: Whether to run the browser in headless mode. Defaults to False.
            port: The port number for the CDP endpoint. Anonymous launches use an
                OS-assigned port; explicitly configured launches retain DEFAULT_CDP_PORT.
            args: Additional command-line arguments to pass to Chromium. Defaults to None.
                Example: ["--disable-blink-features=AutomationControlled", "--window-size=1920,1080"]

        Returns:
            SkyvernBrowser: A browser instance with Skyvern capabilities.
        """

        from skyvern.library import local_browser_profile  # noqa: PLC0415
        from skyvern.library.skyvern_browser import SkyvernBrowser  # noqa: PLC0415
        from skyvern.webeye import internal_address_rules  # noqa: PLC0415

        playwright = await self._get_playwright()

        use_instance_defaults = user_data_dir is None and port is None
        managed_profile: local_browser_profile.LocalBrowserProfile | None = None
        if use_instance_defaults:
            managed_profile = local_browser_profile.create_local_browser_profile()
            user_data_path = (
                managed_profile.path
                if managed_profile is not None
                else pathlib.Path(tempfile.mkdtemp(prefix="skyvern-browser-"))
            )
            launch_port = 0
        elif user_data_dir:
            user_data_path = pathlib.Path(user_data_dir)
            launch_port = port if port is not None else DEFAULT_CDP_PORT
        else:
            user_data_path = pathlib.Path(tempfile.gettempdir()) / "skyvern-browser"
            launch_port = port if port is not None else DEFAULT_CDP_PORT

        launch_args = [
            f"--remote-debugging-port={launch_port}",
        ]
        if args:
            launch_args.extend(args)

        if managed_profile is not None and not managed_profile.revalidate():
            deleted = await asyncio.to_thread(local_browser_profile.cleanup_local_browser_profile, managed_profile)
            if not deleted:
                LOG.warning("local_browser_profile_cleanup_deferred", user_data_dir=str(user_data_path))
            raise RuntimeError("Local browser profile identity changed before Chromium launch")

        browser_context = None
        try:
            browser_context = await internal_address_rules.launch_persistent_context(
                playwright.chromium,
                allowed_hosts=("localhost", "127.0.0.1", "0.0.0.0", "::1"),
                user_data_dir=str(user_data_path),
                headless=headless,
                args=launch_args,
            )
            resolved_port = await _read_devtools_active_port(user_data_path) if use_instance_defaults else launch_port
            browser_address = f"http://localhost:{resolved_port}"
            return SkyvernBrowser(
                self,
                browser_context,
                browser_address=browser_address,
                local_cdp_port=resolved_port,
                local_user_data_dir=str(user_data_path),
                local_user_data_dir_owned=use_instance_defaults,
                local_browser_profile=managed_profile,
            )
        except BaseException:
            if browser_context is not None:
                try:
                    await browser_context.close()
                except BaseException:
                    LOG.warning("local_browser_context_close_rollback_failed", exc_info=True)
            if use_instance_defaults:
                deleted = await asyncio.to_thread(
                    local_browser_profile.cleanup_local_browser_profile, managed_profile or user_data_path
                )
                if not deleted:
                    LOG.warning("local_browser_profile_cleanup_deferred", user_data_dir=str(user_data_path))
            raise

    async def connect_to_browser_over_cdp(self, cdp_url: str) -> SkyvernBrowser:
        """Connect to an existing browser instance via Chrome DevTools Protocol (CDP).

        Use this to connect to a browser that's already running with CDP enabled,
        whether local or remote. The Python SDK requires the `skyvern[local]` extra
        because Playwright runs in the SDK process even for a remote browser.

        Args:
            cdp_url: An HTTP discovery URL (e.g., "http://localhost:9222") or the
                full browser-level CDP WebSocket URL (e.g., a hosted `wss://` URL).

        Returns:
            SkyvernBrowser: A browser instance connected to the existing browser.
        """
        return await self._connect_to_browser_over_cdp(cdp_url)

    async def _connect_to_browser_over_cdp(
        self, cdp_url: str, *, address_to_check: str | None = None
    ) -> SkyvernBrowser:
        """With ``address_to_check``, the normal form of ``cdp_url``, the address check covers the whole connection."""
        from skyvern.library.skyvern_browser import SkyvernBrowser  # noqa: PLC0415

        playwright = await self._get_playwright()
        if address_to_check is None:
            browser = await playwright.chromium.connect_over_cdp(cdp_url)
        else:
            from skyvern.webeye.cdp_retry import connect_over_cdp_with_retry  # noqa: PLC0415

            browser = await connect_over_cdp_with_retry(playwright, address_to_check, retry=False)
        try:
            browser_context = browser.contexts[0] if browser.contexts else await browser.new_context()
        except BaseException:
            await _drop_cdp_connection(browser)
            raise
        return SkyvernBrowser(self, browser_context, browser_address=cdp_url)

    async def connect_to_browser_extension(self, runtime: BrowserExtensionRuntime) -> SkyvernBrowser:
        from skyvern.library.skyvern_browser import SkyvernBrowser  # noqa: PLC0415

        playwright = await self._get_playwright()
        browser = await playwright.chromium.connect_over_cdp(runtime.cdp_ws_url)
        try:
            browser_context = browser.contexts[0] if browser.contexts else await browser.new_context()
        except BaseException:
            await _drop_cdp_connection(browser)
            raise
        return SkyvernBrowser(self, browser_context)

    async def connect_to_cloud_browser_session(self, browser_session_id: str) -> SkyvernBrowser:
        """Connect to an existing cloud-hosted browser session by ID.

        Args:
            browser_session_id: The ID of the cloud browser session to connect to.

        Returns:
            SkyvernBrowser: A browser instance connected to the cloud session.
        """
        self._ensure_cloud_environment()
        browser_session = await self.get_browser_session(browser_session_id)
        if self._environment == SkyvernEnvironment.CLOUD:
            LOG.info(
                "Connecting to existing cloud browser session",
                url=_get_browser_session_url(browser_session),
            )
        else:
            LOG.info(
                "Connecting to existing cloud browser session", browser_session_id=browser_session.browser_session_id
            )
        return await self._connect_to_cloud_browser_session(browser_session)

    async def launch_cloud_browser(
        self,
        *,
        timeout: int | None = None,
        proxy_location: ProxyLocationInput = None,
        extensions: list[Extensions] | None = None,
        browser_profile_id: str | None = None,
        browser_type: PersistentBrowserType | None = None,
        generate_browser_profile: bool = False,
        browser_settings: BrowserSettings | None = None,
        needs_live_view: bool | None = None,
        bot_protection: BotProtection | None = None,
    ) -> SkyvernBrowser:
        """Launch a new cloud-hosted browser session.

        This creates a new browser session in Skyvern's cloud infrastructure and connects to it.

        Args:
            timeout: Timeout in minutes for the session. Timeout is applied after the session is started.
                Must be between 5 and 240; values above 240 are rejected with a 400. Defaults to 60.
            proxy_location: Geographic proxy location to route the browser traffic through.
                This is only available in Skyvern Cloud.
            extensions: Browser extensions to install in the session.
            browser_profile_id: Browser profile ID to load into the session.
            browser_type: Browser engine for the session (msedge, chrome, or stealth-chromium).
            generate_browser_profile: Save the session's browser state when it ends, so a browser profile can be
                created from the session.
            browser_settings: Settings applied when the session's browser is created. A timezone_id here takes
                precedence over the timezone implied by proxy_location.
            needs_live_view: Whether a person will watch this session's browser live.
            bot_protection: The bot protection the target site uses, such as a captcha, when known.

        Returns:
            SkyvernBrowser: A browser instance connected to the new cloud session.
        """
        from skyvern.exceptions import require_local_extra_modules  # noqa: PLC0415

        self._ensure_cloud_environment()
        # The account pays for an open session, so a missing extra has to show before one is created.
        require_local_extra_modules("skyvern.library.skyvern_browser")
        create_kwargs: dict[str, Any] = {
            "timeout": timeout,
            "proxy_location": proxy_location_to_request(proxy_location),
        }
        if extensions is not None:
            create_kwargs["extensions"] = extensions
        if browser_profile_id is not None:
            create_kwargs["browser_profile_id"] = browser_profile_id
        if browser_type is not None:
            create_kwargs["browser_type"] = browser_type
        if generate_browser_profile:
            create_kwargs["generate_browser_profile"] = True
        if browser_settings is not None:
            create_kwargs["browser_settings"] = browser_settings
        if needs_live_view is not None:
            create_kwargs["needs_live_view"] = needs_live_view
        if bot_protection is not None:
            create_kwargs["bot_protection"] = bot_protection
        browser_session = await self.create_browser_session(**create_kwargs)
        if self._environment == SkyvernEnvironment.CLOUD:
            LOG.info(
                "Launched new cloud browser session",
                url=_get_browser_session_url(browser_session),
            )
        else:
            LOG.info("Launched new cloud browser session", browser_session_id=browser_session.browser_session_id)
        try:
            return await self._connect_to_cloud_browser_session(browser_session)
        except BaseException:
            # The caller never gets this session, so nobody else would close it.
            try:
                await self.close_browser_session(browser_session.browser_session_id)
            except Exception as error:
                # No traceback here: it prints local variables, and those of the request hold the API key.
                LOG.warning(
                    "Could not close the new cloud browser session",
                    browser_session_id=browser_session.browser_session_id,
                    error=str(error),
                )
            raise

    async def use_cloud_browser(
        self,
        *,
        timeout: int | None = None,
        proxy_location: ProxyLocationInput = None,
    ) -> SkyvernBrowser:
        """Get or create a cloud browser session.

        This method attempts to reuse the most recent available cloud browser session.
        If no session exists, it creates a new one. This is useful for cost efficiency
        and session persistence.

        Args:
            timeout: Timeout in minutes for the session. Timeout is applied after the session is started.
                Must be between 5 and 240; values above 240 are rejected with a 400. Defaults to 60. Only used when creating a new session.
            proxy_location: Geographic proxy location to route the browser traffic through.
                This is only available in Skyvern Cloud. Only used when creating a new session.

        Returns:
            SkyvernBrowser: A browser instance connected to an existing or new cloud session.
        """
        self._ensure_cloud_environment()
        browser_sessions = await self.get_browser_sessions()
        available_sessions = [
            s
            for s in browser_sessions
            if s.runnable_id is None and s.started_at is not None and s.browser_address is not None
        ]
        browser_session = max(available_sessions, key=lambda s: s.started_at, default=None)
        if browser_session is None:
            LOG.info("No existing cloud browser session found, launching a new session")
            return await self.launch_cloud_browser(timeout=timeout, proxy_location=proxy_location)

        if self._environment == SkyvernEnvironment.CLOUD:
            LOG.info(
                "Reusing existing cloud browser session",
                url=_get_browser_session_url(browser_session),
            )
        else:
            LOG.info("Reusing existing cloud browser session", browser_session_id=browser_session.browser_session_id)
        return await self._connect_to_cloud_browser_session(browser_session)

    def _ensure_cloud_environment(self) -> None:
        if self._environment not in (SkyvernEnvironment.CLOUD, SkyvernEnvironment.STAGING):
            raise ValueError("Cloud browser sessions are supported only in the cloud environment")

    async def _connect_to_cloud_browser_session(self, browser_session: BrowserSessionResponse) -> SkyvernBrowser:
        if browser_session.browser_address is None:
            raise ValueError(f"Browser address is missing for session {browser_session.browser_session_id}")

        from skyvern.library.skyvern_browser import SkyvernBrowser  # noqa: PLC0415

        browser_address = browser_session.browser_address
        # The router authenticates the x-api-key header, so a session token in the address is never needed.
        if session_router_session_id(browser_address) is not None:
            browser_address = session_router_url_without_credentials(browser_address)
        playwright = await self._get_playwright()
        browser = await playwright.chromium.connect_over_cdp(browser_address, headers={"x-api-key": self._api_key})
        try:
            await _hand_downloads_back_to_browser(browser, browser_session.browser_session_id)
            browser_context = browser.contexts[0] if browser.contexts else await browser.new_context()
        except BaseException:
            await _drop_cdp_connection(browser)
            raise
        return SkyvernBrowser(
            self,
            browser_context,
            browser_session_id=browser_session.browser_session_id,
            app_url=browser_session.app_url,
            runnable_id=browser_session.runnable_id,
        )

    async def _get_playwright(self) -> Playwright:
        if self._playwright is None:
            from skyvern.exceptions import raise_local_extra_required  # noqa: PLC0415

            # Cloud-API-only SDK users can instantiate Skyvern without server extras,
            # so browser startup keeps its own extra hint at the Playwright boundary.
            try:
                from playwright.async_api import async_playwright  # noqa: PLC0415
            except ImportError as exc:
                raise_local_extra_required("Browser APIs", exc)

            self._playwright = await async_playwright().start()
        return self._playwright

    async def aclose(self) -> None:
        """Close Playwright, embedded server resources, and release all handles."""
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            finally:
                self._playwright = None

        if self._embedded_client is not None:
            from skyvern.library.embedded_server_factory import EmbeddedClient  # noqa: PLC0415

            if isinstance(self._embedded_client, EmbeddedClient):
                await self._embedded_client.embedded_transport.aclose()
            await self._embedded_client.aclose()
            self._embedded_client = None
