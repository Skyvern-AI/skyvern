"""Tests for browser launch error classification in browser_factory.py."""

from skyvern.webeye.browser_factory import (
    _is_browser_profile_corruption_error,
)
from skyvern.webeye.cdp_connection import (
    build_cdp_configuration_error,
)

# -- _is_display_server_error ------------------------------------------------


# -- _is_browser_profile_corruption_error ------------------------------------


class TestIsBrowserProfileCorruptionError:
    """Profile corruption detection must NOT match display-server errors."""

    def test_xserver_error_not_classified_as_corruption(self) -> None:
        error = Exception(
            "BrowserType.launch_persistent_context: Target page, context or browser has been closed\n\n"
            "Browser logs:\n"
            "Looks like you launched a headed browser without having a XServer running.\n"
            "[err] Missing X server or $DISPLAY\n"
            "[err] ui/aura/env.cc: The platform failed to initialize. Exiting."
        )
        assert _is_browser_profile_corruption_error(error) is False

    def test_egl_error_not_classified_as_corruption(self) -> None:
        error = Exception(
            "BrowserType.launch_persistent_context: Target page, context or browser has been closed\n\n"
            "[err] [297028:297028:0407/015340.854525:ERROR:ui/gl/gl_surface_egl.cc:1013] No suitable EGL configs found for initialization.\n"
            "[err] [297028:297028:0407/015340.854713:ERROR:gpu/ipc/service/gpu_init.cc:118] CollectGraphicsInfo failed."
        )
        assert _is_browser_profile_corruption_error(error) is False

    def test_failed_to_launch(self) -> None:
        error = Exception("failed to launch chromium")
        assert _is_browser_profile_corruption_error(error) is True

    def test_unrelated_error_is_not_corruption(self) -> None:
        error = Exception("network timeout after 30 seconds")
        assert _is_browser_profile_corruption_error(error) is False


# -- CDP connection diagnostics ---------------------------------------------


class TestCdpConnectionDiagnostics:
    """Detect non-CDP listeners on a configured CDP HTTP endpoint."""

    def test_host_docker_internal_guidance_mentions_gateway_ip(self) -> None:
        error = Exception(
            "BrowserType.connect_over_cdp: Unexpected status 500 when connecting to "
            "http://host.docker.internal:9222/json/version/. This does not look like a "
            "DevTools server, try connecting via ws://."
        )

        configuration_error = build_cdp_configuration_error(
            "http://host.docker.internal:9222/",
            error,
        )

        assert configuration_error is not None
        message = str(configuration_error)
        assert "host.docker.internal" in message
        assert "Docker host gateway IPv4" in message

    def test_direct_websocket_errors_are_not_rewritten(self) -> None:
        error = Exception("WebSocket was closed before the connection was established")

        assert (
            build_cdp_configuration_error(
                "ws://127.0.0.1:9222/devtools/browser/abc",
                error,
            )
            is None
        )
