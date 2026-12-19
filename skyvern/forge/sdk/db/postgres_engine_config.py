import shlex
from collections.abc import Mapping
from typing import Any
from uuid import uuid4

import structlog
from sqlalchemy.engine import make_url

from skyvern.config import settings

LOG = structlog.get_logger()

# Transaction-pooler compatibility is intentionally scoped to standard :6543 deployments.
TRANSACTION_POOLER_PORT = 6543
_ENFORCING_SSL_MODES = frozenset({"require", "verify-ca", "verify-full"})


def _query_values(query: Mapping[str, "str | tuple[str, ...]"], key: str) -> tuple[str, ...]:
    value = query.get(key)
    if value is None:
        return ()
    values = value if isinstance(value, tuple) else (value,)
    return tuple(part for item in values for part in item.split(",") if part)


def _parse_port(port: str) -> int | None:
    try:
        return int(port)
    except ValueError:
        return None


def _query_host_port(host: str) -> int | None:
    if host.startswith("["):
        _, separator, port = host.rpartition("]:")
        if not separator:
            return None
        return _parse_port(port)

    _, separator, port = host.rpartition(":")
    if not separator:
        return None
    return _parse_port(port)


def _query_targets_transaction_pooler(query: Mapping[str, "str | tuple[str, ...]"]) -> bool:
    # Startup args cannot vary by fallback target, so use pooler-safe args if any
    # query-level fallback host may connect through the transaction pooler.
    host_ports = (_query_host_port(host) for host in _query_values(query, "host"))
    query_ports = (_parse_port(port) for port in _query_values(query, "port"))
    return TRANSACTION_POOLER_PORT in host_ports or TRANSACTION_POOLER_PORT in query_ports


def _query_pins_every_host_port(query: Mapping[str, "str | tuple[str, ...]"]) -> bool:
    # A query host without its own port inherits the authority port, so the authority
    # port only stops being a target when every query host names a port itself.
    hosts = _query_values(query, "host")
    if not hosts:
        return False
    if _query_values(query, "port"):
        return True
    return all(_query_host_port(host) is not None for host in hosts)


def _is_transaction_pooler(database_string: str) -> bool:
    try:
        database_url = make_url(database_string)
    except Exception:
        return False
    if _query_targets_transaction_pooler(database_url.query):
        return True
    if _query_pins_every_host_port(database_url.query):
        return False
    return database_url.port == TRANSACTION_POOLER_PORT


def _query_last_value(query: Mapping[str, "str | tuple[str, ...]"], key: str) -> str | None:
    value = query.get(key)
    if isinstance(value, tuple):
        value = value[-1] if value else None
    return value


def _has_enforcing_ssl(query: Mapping[str, "str | tuple[str, ...]"], key: str) -> bool:
    value = _query_last_value(query, key)
    return value in _ENFORCING_SSL_MODES


def _require_pooler_ssl(
    connect_args: dict[str, Any],
    query: Mapping[str, "str | tuple[str, ...]"],
    key: str,
    query_keys: tuple[str, ...] | None = None,
    logger: Any = LOG,
) -> None:
    query_keys = query_keys or (key,)
    if any(_has_enforcing_ssl(query, query_key) for query_key in query_keys):
        return

    connect_args[key] = "require"
    overridden_key = None
    overridden_value = None
    for query_key in query_keys:
        overridden_value = _query_last_value(query, query_key)
        if overridden_value is not None:
            overridden_key = query_key
            break

    if overridden_key is not None and overridden_value is not None:
        logger.debug(
            "Overriding non-enforcing Postgres pooler SSL mode",
            ssl_key=overridden_key,
            ssl_mode=overridden_value,
            required_ssl_mode="require",
        )


def _postgres_options(query: Mapping[str, "str | tuple[str, ...]"]) -> str | None:
    existing_options = query.get("options")
    if isinstance(existing_options, tuple):
        existing_options = " ".join(existing_options)
    return existing_options


def _direct_psycopg_options(query: Mapping[str, "str | tuple[str, ...]"]) -> str:
    timeout_option = f"-c statement_timeout={settings.DATABASE_STATEMENT_TIMEOUT_MS}"
    existing_options = _postgres_options(query)
    if existing_options:
        return f"{existing_options} {timeout_option}"
    return timeout_option


def _postgres_options_server_settings(query: Mapping[str, "str | tuple[str, ...]"]) -> dict[str, str]:
    options = _postgres_options(query)
    if not options:
        return {}

    try:
        option_parts = shlex.split(options)
    except ValueError:
        return {}

    server_settings: dict[str, str] = {}
    index = 0
    while index < len(option_parts):
        option = option_parts[index]
        setting = None
        if option == "-c" and index + 1 < len(option_parts):
            index += 1
            setting = option_parts[index]
        elif option.startswith("-c") and len(option) > 2:
            setting = option[2:]

        if setting and "=" in setting:
            key, value = setting.split("=", 1)
            if key:
                server_settings[key] = value
        index += 1

    return server_settings


def _direct_asyncpg_server_settings(query: Mapping[str, "str | tuple[str, ...]"]) -> dict[str, str]:
    server_settings = _postgres_options_server_settings(query)
    server_settings["statement_timeout"] = str(settings.DATABASE_STATEMENT_TIMEOUT_MS)
    return server_settings


def _asyncpg_prepared_statement_name() -> str:
    return f"__asyncpg_{uuid4()}__"


def _postgres_connect_args(database_string: str, logger: Any = LOG) -> dict[str, Any]:
    connect_args: dict[str, Any] = {}
    try:
        database_url = make_url(database_string)
    except Exception:
        database_url = None

    drivername = database_url.drivername if database_url else ""
    is_psycopg = drivername in {"postgresql+psycopg", "postgresql+psycopg_async"}
    is_asyncpg = drivername == "postgresql+asyncpg"

    if not _is_transaction_pooler(database_string):
        if is_psycopg:
            connect_args["options"] = _direct_psycopg_options(database_url.query if database_url else {})
        if is_asyncpg:
            connect_args["server_settings"] = _direct_asyncpg_server_settings(
                database_url.query if database_url else {}
            )
        return connect_args

    existing_query = database_url.query if database_url else {}
    if is_psycopg:
        connect_args["prepare_threshold"] = None
        _require_pooler_ssl(connect_args, existing_query, "sslmode", logger=logger)
    if is_asyncpg:
        # Disable both asyncpg's native prepared-statement cache and SQLAlchemy's
        # own per-connection cache; either one reuses prepared statements across
        # pooled server connections, which the transaction pooler can't honor.
        connect_args["statement_cache_size"] = 0
        connect_args["prepared_statement_cache_size"] = 0
        # SQLAlchemy/asyncpg call this zero-arg hook for each prepared statement.
        connect_args["prepared_statement_name_func"] = _asyncpg_prepared_statement_name
        _require_pooler_ssl(connect_args, existing_query, "ssl", query_keys=("ssl", "sslmode"), logger=logger)
    return connect_args


def _normalize_asyncpg_ssl_query(database_string: str, connect_args: dict[str, Any]) -> str:
    try:
        database_url = make_url(database_string)
    except Exception:
        return database_string

    if database_url.drivername != "postgresql+asyncpg":
        return database_string

    query = dict(database_url.query)
    sslmode = _query_last_value(query, "sslmode")
    if sslmode is None and "ssl" not in query:
        return database_string

    if sslmode is not None:
        query.pop("sslmode", None)

    if "ssl" in connect_args:
        query.pop("ssl", None)
    elif sslmode in _ENFORCING_SSL_MODES:
        connect_args["ssl"] = sslmode
        query.pop("ssl", None)
    elif sslmode is not None and "ssl" not in query:
        connect_args["ssl"] = sslmode

    return database_url.set(query=query).render_as_string(hide_password=False)


def _strip_postgres_options_query(database_string: str) -> str:
    try:
        database_url = make_url(database_string)
    except Exception:
        return database_string

    if "options" not in database_url.query:
        return database_string

    is_psycopg = database_url.drivername in {"postgresql+psycopg", "postgresql+psycopg_async"}
    is_asyncpg = database_url.drivername == "postgresql+asyncpg"
    if not _is_transaction_pooler(database_string) and not (is_psycopg or is_asyncpg):
        return database_string

    query = dict(database_url.query)
    query.pop("options", None)
    return database_url.set(query=query).render_as_string(hide_password=False)


def postgres_engine_config_kwargs(database_string: str, logger: Any = LOG) -> tuple[str, dict[str, Any]]:
    connect_args = _postgres_connect_args(database_string, logger=logger)
    database_string = _strip_postgres_options_query(database_string)
    return _normalize_asyncpg_ssl_query(database_string, connect_args), connect_args
