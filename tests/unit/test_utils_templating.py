import pytest
from jinja2.exceptions import SecurityError
from jinja2.sandbox import SandboxedEnvironment

from skyvern.core.script_generations import real_skyvern_page_ai
from skyvern.forge.sdk.workflow import context_manager
from skyvern.forge.sdk.workflow.models import _jinja, block
from skyvern.services import script_service, workflow_script_service
from skyvern.utils.templating import get_missing_variables
from tests.unit.conftest import make_block_output_parameter


@pytest.mark.parametrize(
    "template,data,expected",
    [
        ("", {}, set()),
        ("Hello {{ name }}", {"name": "World"}, set()),
        ("Hello {{ name }}", {"age": 30}, {"name"}),
        ("{{ one }}", {"one": 1, "two": 2}, set()),  # extra vars allowed
        # nested (dotted) variables
        ("{{ user.name }}", {"user": {"name": "Alice"}}, set()),
        ("{{ user.name }}", {"user": {"age": 30}}, {"user.name"}),
        # list access
        ("{{ items[0] }}", {}, {"items"}),
        ("{{ items[0] }}", {"items": [1, 2, 3]}, set()),
        ("{{ items[0] }}", {"items": []}, {"items[0]"}),
        # deeply nested lists and dicts
        ("{{ data.users[0].name }}", {"data": {"users": [{"name": "Bob"}]}}, set()),
        ("{{ data.users[0].name }}", {"data": {"users": [{}]}}, {"data.users[0].name"}),
        ("{{ data.users[0].name }}", {"data": {}}, {"data.users[0].name"}),
    ],
)
def test_get_missing_variables(template, data, expected):
    missing_vars = get_missing_variables(template, data)
    assert missing_vars == expected


@pytest.mark.parametrize(
    "gadget",
    [
        "{{ ''.__class__.__mro__[1].__subclasses__() }}",
        "{{ [].__class__.__base__ }}",
        "{% for cls in ().__class__.__bases__ %}{{ cls }}{% endfor %}",
    ],
)
def test_get_missing_variables_never_renders_gadgets_unsandboxed(gadget):
    with pytest.raises(SecurityError):
        get_missing_variables(gadget, {})


@pytest.mark.parametrize(
    "env",
    [
        block.jinja_sandbox_env,
        context_manager.jinja_sandbox_env,
        _jinja.jinja_json_finalize_required_binding_env,
        _jinja.jinja_json_finalize_strict_env,
        real_skyvern_page_ai.jinja_sandbox_env,
        script_service.jinja_sandbox_env,
        workflow_script_service.jinja_sandbox_env,
        workflow_script_service.strict_jinja_sandbox_env,
    ],
)
def test_workflow_templates_read_only_the_fields_of_a_model(env: SandboxedEnvironment) -> None:
    """Catches a workflow template that can use more of a model than its fields."""
    data = {"parameter": make_block_output_parameter("first_output")}
    assert env.from_string("{{ parameter.key }}").render(data) == "first_output"
    assert env.from_string("{{ parameter.model_fields_set | default('no field') }}").render(data) == "no field"
    with pytest.raises(SecurityError):
        env.from_string("{{ parameter.model_dump() }}").render(data)
