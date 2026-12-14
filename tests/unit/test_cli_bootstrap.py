from __future__ import annotations

import json
import subprocess
import sys
import types

import skyvern._cli_bootstrap as cli_bootstrap
from skyvern.utils.env_paths import BACKEND_ENV_INTENT_ENV_VAR, EnvIntent


def test_bootstrap_logging_does_not_import_settings() -> None:
    script = """
import json
import sys
from skyvern._cli_bootstrap import configure_cli_bootstrap_logging
before = "skyvern.config" in sys.modules
configure_cli_bootstrap_logging()
after = "skyvern.config" in sys.modules
print(json.dumps({"before": before, "after": after}))
"""
    result = subprocess.run([sys.executable, "-c", script], text=True, capture_output=True, check=True)

    assert json.loads(result.stdout) == {"before": False, "after": False}


def test_prepare_cli_runtime_loads_env_before_logger(monkeypatch, tmp_path) -> None:
    calls: list[str] = []
    project_env = tmp_path / ".skyvern" / ".env"
    project_env.parent.mkdir(parents=True)
    project_env.write_text("SKYVERN_API_KEY=project-key\n")

    fake_forge_log = types.ModuleType("skyvern.forge.sdk.forge_log")

    def fake_setup_logger() -> None:
        assert cli_bootstrap.os.environ[BACKEND_ENV_INTENT_ENV_VAR] == EnvIntent.CLOUD.value
        assert cli_bootstrap.os.environ["SKYVERN_API_KEY"] == "project-key"
        calls.append("setup")

    fake_forge_log.setup_logger = fake_setup_logger

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    # prepare_cli_runtime writes os.environ directly, and delenv on an unset variable records nothing to undo,
    # so each is set first to make teardown remove what the call loads.
    for name in ("SKYVERN_API_KEY", BACKEND_ENV_INTENT_ENV_VAR):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    monkeypatch.setattr(cli_bootstrap, "_RUNTIME_LOGGING_CONFIGURED", False)
    monkeypatch.setattr(cli_bootstrap, "_CLI_RUNTIME_PREPARED", False)
    monkeypatch.setitem(sys.modules, "skyvern.forge.sdk.forge_log", fake_forge_log)

    assert cli_bootstrap.prepare_cli_runtime(intent=EnvIntent.CLOUD) == project_env
    assert calls == ["setup"]
