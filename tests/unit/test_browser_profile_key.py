from __future__ import annotations

from hashlib import sha256

import pytest

from skyvern.forge.sdk.workflow.browser_profile_key import (
    build_browser_profile_key_digest,
    build_workflow_browser_session_storage_key,
    render_browser_profile_key,
    validate_browser_profile_key,
)


class _UnmaterializableString(str):
    def __add__(self, value: object) -> str:
        raise AssertionError("template materialized oversized concatenation")

    def __mod__(self, value: object) -> str:
        raise AssertionError("template materialized oversized formatting")

    def __mul__(self, value: int) -> str:
        raise AssertionError("template materialized an oversized repetition")

    def center(self, width: int, fillchar: str = " ") -> str:
        raise AssertionError("template materialized oversized padding")

    def expandtabs(self, tabsize: int = 8) -> str:
        raise AssertionError("template materialized oversized tab expansion")

    def join(self, iterable: object) -> str:
        raise AssertionError("template materialized an oversized join")

    def ljust(self, width: int, fillchar: str = " ") -> str:
        raise AssertionError("template materialized oversized padding")

    def replace(self, old: str, new: str, count: int = -1) -> str:
        raise AssertionError("template materialized an oversized replacement")

    def rjust(self, width: int, fillchar: str = " ") -> str:
        raise AssertionError("template materialized oversized padding")

    def translate(self, table: object) -> str:
        raise AssertionError("template materialized oversized translation")

    def zfill(self, width: int) -> str:
        raise AssertionError("template materialized oversized padding")


class _UnmaterializableInt(int):
    def __mul__(self, value: object) -> int:
        raise AssertionError("template evaluated oversized multiplication")

    def __pow__(self, value: int, modulo: int | None = None) -> int:
        raise AssertionError("template evaluated oversized exponentiation")


class _Unformattable:
    def __format__(self, format_spec: str) -> str:
        raise AssertionError("template materialized oversized formatting")

    def __str__(self) -> str:
        raise AssertionError("template materialized an oversized string conversion")


class _UnmaterializableList(list[str]):
    def __mul__(self, value: int) -> list[str]:
        raise AssertionError("template materialized an oversized nested list")


def test_plain_browser_profile_key_is_literal_text() -> None:
    assert render_browser_profile_key("credential_id", {"credential_id": "cred_123"}) == "credential_id"


def test_template_browser_profile_key_returns_none_when_missing_or_empty() -> None:
    assert render_browser_profile_key("{{ credential_id }}", {}) is None
    assert render_browser_profile_key("{{ credential_id }}", {"credential_id": "   "}) is None

    assert render_browser_profile_key("{{ account.id }}", {"account": {"id": "acct_123"}}) == "acct_123"
    assert render_browser_profile_key("acct-{{ account[0] }}", {"account": "alpha"}) == "acct-a"
    assert render_browser_profile_key("acct-{{ account[-1] }}", {"account": "alpha"}) == "acct-a"
    assert render_browser_profile_key("{{ account | lower }}", {"account": "ALPHA"}) == "alpha"
    assert render_browser_profile_key('{{ account or "default" }}', {}) == "default"
    assert render_browser_profile_key("{{ 'a' + 'b' }}", {}) == "ab"
    assert render_browser_profile_key("{{ 'x' * 2 }}", {}) == "xx"
    assert render_browser_profile_key("{{ 2 ** 8 }}", {}) == "256"
    assert render_browser_profile_key("{{ 7 % 4 }}", {}) == "3"
    assert render_browser_profile_key("{{ '%04d' % 7 }}", {}) == "0007"
    assert render_browser_profile_key("{{ '%.2f' % 1.5 }}", {}) == "1.50"
    assert render_browser_profile_key("{{ '%(account)s' % {'account': 'a'} }}", {}) == "a"
    assert render_browser_profile_key("{{ '{}-{}'.format('a', 'b') }}", {}) == "a-b"
    assert render_browser_profile_key("{{ '{:.2f}'.format(1.5) }}", {}) == "1.50"
    unicode_limit = "é" * 2048
    assert render_browser_profile_key("{{ '{:.4096s}'.format(value) }}", {"value": unicode_limit}) == unicode_limit
    assert render_browser_profile_key("{{ '{:{fill}>{width}}'.format('x', fill='-', width=3) }}", {}) == "--x"
    assert render_browser_profile_key("{{ '{account}'.format_map(values) }}", {"values": {"account": "a"}}) == "a"
    assert render_browser_profile_key("{{ 'x'.center(3, '-') }}", {}) == "-x-"
    assert render_browser_profile_key("{{ 'x'.ljust(2, '-') }}", {}) == "x-"
    assert render_browser_profile_key("{{ 'x\ty'.expandtabs(2) }}", {}) == "x y"
    assert render_browser_profile_key("{{ '-'.join(['a', 'b']) }}", {}) == "a-b"
    assert render_browser_profile_key("{{ '-'.join(values) }}", {"values": iter(["a", "b"])}) == "a-b"
    assert render_browser_profile_key("{{ 'abc'.translate(table) }}", {"table": {97: "xy", 98: None, 99: 100}}) == "xyd"
    assert render_browser_profile_key("{{ 'x' | center(3) }}", {}) == "x"
    assert render_browser_profile_key("{{ 'a\nb' | indent(2) }}", {}) == "a\n  b"
    assert render_browser_profile_key("{{ 'abcd' | wordwrap(2) }}", {}) == "ab\ncd"
    assert render_browser_profile_key("{{ ['a', 'b'] | join('-') }}", {}) == "a-b"
    assert render_browser_profile_key("{{ '%s' | format('x') }}", {}) == "x"
    assert render_browser_profile_key("{{ value | replace('x', 'y') }}", {"value": "xx"}) == "yy"
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key("{{ value + 'y' }}", {"value": _UnmaterializableString("x" * 4096)})
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key("{% set x = 'x' %}" + "{% set x = x + x %}" * 36 + "{{ x }}", {})
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key("{% set x = ['x'] %}" + "{% set x = x + x %}" * 20 + "{{ x }}", {})
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key("{{ value * 4097 }}", {"value": _UnmaterializableString("x")})
    oversized_int = _UnmaterializableInt(1 << 20_000)
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key("{{ value * value }}", {"value": oversized_int})
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key("{{ value ** 10000000000 }}", {"value": _UnmaterializableInt(2)})
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key("{{ 2 ** 10000000000 }}", {})
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key("{{ value * 4096 }}", {"value": _UnmaterializableList(["x" * 4096])})
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key("{{ [['x' * 4096] * 4096] * 4096 }}", {})
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key(
            "{{ value.replace('x', replacement) }}",
            {"value": _UnmaterializableString("x" * 4096), "replacement": "y" * 4096},
        )
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key(
            "{{ value | replace('x', replacement) }}",
            {"value": "x" * 4096, "replacement": "y" * 4096},
        )
    for method in ("center", "ljust", "rjust", "zfill"):
        with pytest.raises(ValueError, match="4096 bytes"):
            render_browser_profile_key(
                "{{ value." + method + "(1000000000) }}", {"value": _UnmaterializableString("x")}
            )
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key("{{ 'x'.center(1000000000) }}", {})
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key("{{ value.expandtabs(1000000000) }}", {"value": _UnmaterializableString("\t")})
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key(
            "{{ value.translate(table) }}",
            {"value": _UnmaterializableString("xx"), "table": {120: "x" * 4096}},
        )
    translation_table: list[str | None] = [None] * 121
    translation_table[120] = "x" * 4096
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key(
            "{{ value.translate(table) }}",
            {"value": _UnmaterializableString("xx"), "table": translation_table},
        )
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key(
            "{{ 'x'.translate({120: 'x' * 4096}).translate({120: 'x' * 4096}).translate({120: 'x' * 4096}) }}",
            {},
        )
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key(
            "{{ separator.join(values) }}", {"separator": _UnmaterializableString(","), "values": ["x" * 4096] * 2}
        )
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key(
            "{{ format_string % value }}",
            {"format_string": _UnmaterializableString("%1000000000s"), "value": "x"},
        )
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key("{{ '%1000000000s' % 'x' }}", {})
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key("{{ '%*s' % (1000000000, 'x') }}", {})
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key("{{ '%.4000f' % value }}", {"value": 1e308})
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key("{{ '%4096s' % value }}", {"value": "é" * 10})
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key(
            "{{ format_string.format(value) }}", {"format_string": "{:1000000000}", "value": _Unformattable()}
        )
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key("{{ '{:1000000000}'.format('x') }}", {})
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key("{{ '{:>{}}'.format('x', 1000000000) }}", {})
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key("{{ '{:.4000f}'.format(value) }}", {"value": 1e308})
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key("{{ '{:4096s}'.format(value) }}", {"value": "é" * 10})
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key("{{ value | center(1000000000) }}", {"value": _UnmaterializableString("x")})
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key(
            "{{ value | indent(width) }}", {"value": "x\nx", "width": _UnmaterializableString("y" * 4096)}
        )
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key(
            "{{ value | wordwrap(1, wrapstring=wrapstring) }}",
            {"value": "xx", "wrapstring": _UnmaterializableString("y" * 4096)},
        )
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key("{{ values | join(',') }}", {"values": [_Unformattable()]})
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key(
            "{{ format_string | format(value) }}",
            {"format_string": _UnmaterializableString("%1000000000s"), "value": "x"},
        )
    with pytest.raises(ValueError, match="4096 bytes"):
        render_browser_profile_key("{{ value }}", {"value": "x" * 4097})
    with pytest.raises(ValueError, match="at most 64 lookup levels"):
        render_browser_profile_key("{{ a" + ".a" * 2_000 + " }}", {})
    with pytest.raises(ValueError, match="nesting is too deep"):
        render_browser_profile_key("{{ " + "(" * 1_500 + "a" + ")" * 1_500 + " }}", {})


def test_jinja_browser_profile_key_renders_from_parameters() -> None:
    assert (
        render_browser_profile_key("{{ region }}:{{ credential_id }}", {"region": "us", "credential_id": "cred_123"})
        == "us:cred_123"
    )


def test_validate_browser_profile_key_rejects_invalid_jinja() -> None:
    with pytest.raises(ValueError, match="valid workflow identity template"):
        validate_browser_profile_key("{{ credential_id")


def test_segmented_storage_key_uses_stable_hashed_suffix() -> None:
    digest = sha256(b"cred_123").hexdigest()[:24]
    assert build_workflow_browser_session_storage_key("wpid_test", "cred_123") == f"wpid_test/profile_segments/{digest}"
    assert build_browser_profile_key_digest("cred_123") == digest


def test_empty_storage_key_keeps_legacy_workflow_key() -> None:
    assert build_workflow_browser_session_storage_key("wpid_test", None) == "wpid_test"
    assert build_browser_profile_key_digest(None) == ""
