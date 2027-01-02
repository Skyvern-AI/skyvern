import json
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image
from typer.testing import CliRunner

from skyvern.cli.commands import browser


@pytest.fixture
def capture(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> bytes:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SKYVERN_MCP_ARTIFACT_DIR", str(tmp_path))
    monkeypatch.setattr(browser, "prepare_cli_runtime", MagicMock())
    monkeypatch.setattr(browser, "capture_cli_tool_call", MagicMock())
    monkeypatch.setattr(browser, "load_state", lambda: None)
    image = Image.new("RGB", (100, 100))
    image.save("before.png")
    image.paste((0, 0, 1), (12, 20, 22, 30))
    data = BytesIO()
    image.save(data, format="PNG")
    page = MagicMock()
    page.locator.return_value.screenshot = AsyncMock(return_value=data.getvalue())
    session = MagicMock(get_working_page=AsyncMock(return_value=page))
    monkeypatch.setattr(browser, "_connect_browser", AsyncMock(return_value=session))
    return data.getvalue()


def _screenshot(*options: str, success: bool = True) -> dict:
    args = ["screenshot", "--cdp", "ws://localhost", "--selector", "#cart", "--json", *options]
    result = CliRunner().invoke(browser.browser_app, args)
    assert result.exit_code == (0 if success else 1), result.output
    envelope = json.loads(result.stdout)
    assert envelope["ok"] is success
    return envelope["data" if success else "error"]


def test_screenshot_diff_counts_each_changed_pixel_once(capture: bytes) -> None:
    data = _screenshot("--baseline", "before.png", "--diff-output", "out/mask.png")
    assert Path(data["path"]).read_bytes() == capture
    assert data["changed"] is True
    assert data["changed_pixels"] == 100
    assert data["diff_percentage"] == 1.0
    assert data["diff_bbox"] == [12, 20, 22, 30]
    with Image.open(data["diff_image"]) as mask:
        assert mask.getpixel((12, 20)) == 255
        assert mask.getpixel((22, 30)) == 0


def test_screenshot_comparison_is_optional(capture: bytes) -> None:
    original = _screenshot("--output", "current.png")
    assert original == {"path": "current.png", "bytes": len(capture), "full_page": False}
    data = _screenshot("--baseline", "current.png")
    assert data["changed"] is False
    assert data["changed_pixels"] == data["diff_percentage"] == 0
    assert data["diff_bbox"] is None
    assert "diff_image" not in data


@pytest.mark.parametrize(
    "options",
    [
        ["--diff-output", "mask.png"],
        ["--baseline", "before.png", "--output", "./before.png"],
        ["--baseline", "before.png", "--diff-output", "before.png"],
        ["--baseline", "before.png", "--output", "same.png", "--diff-output", "same.png"],
    ],
)
def test_screenshot_rejects_unsafe_options(capture: bytes, options: list[str]) -> None:
    before = Path("before.png")
    original = before.read_bytes()
    assert _screenshot(*options, success=False)["message"]
    assert before.read_bytes() == original
    assert not Path("same.png").exists()
    assert not Path("mask.png").exists()


def test_screenshot_rejects_different_dimensions(capture: bytes) -> None:
    Image.new("RGB", (50, 50)).save("smaller.png")
    error = _screenshot("--baseline", "smaller.png", "--output", "out.png", success=False)
    assert "50x50" in error["message"] and "100x100" in error["message"]
    assert not Path("out.png").exists()


@pytest.mark.parametrize("baseline", ["missing.png", "invalid.png"])
def test_screenshot_rejects_unreadable_baseline(capture: bytes, baseline: str) -> None:
    Path("invalid.png").write_bytes(b"invalid image")
    error = _screenshot("--baseline", baseline, "--output", "out.png", success=False)
    assert "--baseline" in error["message"]
    assert not Path("out.png").exists()


def test_screenshot_diff_preserves_alpha_and_mask_size(capture: bytes) -> None:
    with Image.open(BytesIO(capture)) as image:
        before = image.convert("RGBA")
    before.putpixel((4, 8), (0, 0, 0, 128))
    before.save("alpha.png")
    data = _screenshot("--baseline", "alpha.png", "--diff-output", "mask.png")
    assert data["changed_pixels"] == 1
    assert data["diff_bbox"] == [4, 8, 5, 9]
    with Image.open(data["diff_image"]) as mask:
        assert mask.size == (100, 100)
        assert mask.getbbox() == (4, 8, 5, 9)


def test_screenshot_diff_identical_images_write_an_empty_mask(capture: bytes) -> None:
    Path("matching.png").write_bytes(capture)
    data = _screenshot("--baseline", "matching.png", "--diff-output", "mask.png")
    with Image.open(data["diff_image"]) as mask:
        assert mask.size == (100, 100)
        assert mask.getbbox() is None


def test_screenshot_diff_respects_rgb_transparency(capture: bytes) -> None:
    with Image.open(BytesIO(capture)) as image:
        image.save("transparent.png", transparency=(0, 0, 1))
    data = _screenshot("--baseline", "transparent.png")
    assert data["changed_pixels"] == 100


def test_screenshot_diff_respects_recording_policy(capture: bytes, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("skyvern.cli.core.artifacts._may_store", lambda: False)
    monkeypatch.setattr(browser, "_may_store", lambda: False)
    for options in [[], ["--baseline", "before.png"]]:
        data = _screenshot(*options)
        assert data["path"] is None
        assert data["bytes"] == len(capture)
        if options:
            assert data["changed_pixels"] == 100
    for option in ["--output", "--diff-output"]:
        error = _screenshot("--baseline", "before.png", option, "out.png", success=False)
        assert "disabled" in error["message"]
    assert list(Path.cwd().rglob("*.png")) == [Path.cwd() / "before.png"]
    assert data["diff_bbox"] == [12, 20, 22, 30]
