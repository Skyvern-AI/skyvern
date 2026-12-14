"""
Tests for workflow schema field name preservation (SKY-7434).

When a workflow is regenerated (e.g., after adding a new block), the LLM should
preserve field names for unchanged blocks to prevent schema mismatches with
cached block code.
"""

from __future__ import annotations

import pytest
from dotenv import load_dotenv

from skyvern.core.script_generations.generate_script import (
    ScriptBlockSource,
    _build_existing_field_assignments,
)
from skyvern.core.script_generations.generate_workflow_parameters import (
    generate_workflow_parameters_schema,
)
from tests.unit.force_stub_app import start_forge_stub_app

# Load environment variables for real LLM tests
load_dotenv()


class TestBuildExistingFieldAssignments:
    """Test the helper function that builds existing field assignments from cached blocks."""

    def test_returns_empty_dict_when_all_blocks_updated(self):
        """When all blocks are in updated_block_labels, should return empty dict."""
        blocks = [
            {"block_type": "login", "label": "login_block", "task_id": "task_1"},
        ]
        actions_by_task = {
            "task_1": [
                {"action_type": "input_text", "text": "john", "intention": "Enter username"},
            ]
        }
        cached_blocks = {
            "login_block": ScriptBlockSource(
                label="login_block",
                code="async def login_block(): ...",
                run_signature=None,
                workflow_run_id=None,
                workflow_run_block_id=None,
                input_fields=["username"],
            )
        }
        updated_block_labels = {"login_block"}  # Block is updated, should not preserve

        result = _build_existing_field_assignments(blocks, actions_by_task, cached_blocks, updated_block_labels)

        assert result == {}

    def test_preserves_field_names_for_unchanged_blocks(self):
        """Unchanged blocks with input_fields should have their field names preserved."""
        blocks = [
            {"block_type": "login", "label": "login_block", "task_id": "task_1"},
        ]
        actions_by_task = {
            "task_1": [
                {"action_type": "input_text", "text": "john", "intention": "Enter username"},
                {"action_type": "input_text", "text": "pass123", "intention": "Enter password"},
            ]
        }
        cached_blocks = {
            "login_block": ScriptBlockSource(
                label="login_block",
                code="async def login_block(): ...",
                run_signature=None,
                workflow_run_id=None,
                workflow_run_block_id=None,
                input_fields=["user_full_name", "user_password"],
            )
        }
        updated_block_labels: set[str] = set()  # No blocks updated

        result = _build_existing_field_assignments(blocks, actions_by_task, cached_blocks, updated_block_labels)

        # Action 1 -> user_full_name, Action 2 -> user_password
        assert result == {1: "user_full_name", 2: "user_password"}

    def test_preserves_fields_for_multiple_unchanged_blocks(self):
        """Multiple unchanged blocks should each have their fields preserved."""
        blocks = [
            {"block_type": "login", "label": "login_block", "task_id": "task_1"},
            {"block_type": "task", "label": "form_block", "task_id": "task_2"},
        ]
        actions_by_task = {
            "task_1": [
                {"action_type": "input_text", "text": "john", "intention": "Enter username"},
            ],
            "task_2": [
                {"action_type": "input_text", "text": "Acme Inc", "intention": "Enter company"},
            ],
        }
        cached_blocks = {
            "login_block": ScriptBlockSource(
                label="login_block",
                code="...",
                run_signature=None,
                workflow_run_id=None,
                workflow_run_block_id=None,
                input_fields=["username"],
            ),
            "form_block": ScriptBlockSource(
                label="form_block",
                code="...",
                run_signature=None,
                workflow_run_id=None,
                workflow_run_block_id=None,
                input_fields=["company_name"],
            ),
        }
        updated_block_labels: set[str] = set()

        result = _build_existing_field_assignments(blocks, actions_by_task, cached_blocks, updated_block_labels)

        # Action 1 (task_1) -> username, Action 2 (task_2) -> company_name
        assert result == {1: "username", 2: "company_name"}

    def test_mixed_updated_and_unchanged_blocks(self):
        """Only unchanged blocks should have their fields preserved."""
        blocks = [
            {"block_type": "login", "label": "login_block", "task_id": "task_1"},
            {"block_type": "task", "label": "new_block", "task_id": "task_2"},
        ]
        actions_by_task = {
            "task_1": [
                {"action_type": "input_text", "text": "john", "intention": "Enter username"},
            ],
            "task_2": [
                {"action_type": "input_text", "text": "new value", "intention": "Enter something"},
            ],
        }
        cached_blocks = {
            "login_block": ScriptBlockSource(
                label="login_block",
                code="...",
                run_signature=None,
                workflow_run_id=None,
                workflow_run_block_id=None,
                input_fields=["username"],
            ),
            # new_block is not in cached_blocks (it's new)
        }
        updated_block_labels: set[str] = set()

        result = _build_existing_field_assignments(blocks, actions_by_task, cached_blocks, updated_block_labels)

        # Only action 1 should be preserved, action 2 is from a new block
        assert result == {1: "username"}

    def test_skips_non_custom_field_actions(self):
        """Actions that aren't INPUT_TEXT, UPLOAD_FILE, or SELECT_OPTION should be skipped."""
        blocks = [
            {"block_type": "login", "label": "login_block", "task_id": "task_1"},
        ]
        actions_by_task = {
            "task_1": [
                {"action_type": "click", "intention": "Click button"},  # Not a custom field action
                {"action_type": "input_text", "text": "john", "intention": "Enter username"},
            ]
        }
        cached_blocks = {
            "login_block": ScriptBlockSource(
                label="login_block",
                code="...",
                run_signature=None,
                workflow_run_id=None,
                workflow_run_block_id=None,
                input_fields=["username"],  # Only one input field
            )
        }
        updated_block_labels: set[str] = set()

        result = _build_existing_field_assignments(blocks, actions_by_task, cached_blocks, updated_block_labels)

        # The click action is skipped, so input_text is action 1
        assert result == {1: "username"}


class TestGenerateWorkflowParametersSchemaWithExistingFields:
    """Test that the LLM receives existing field names when generating schema."""

    @pytest.fixture(autouse=True)
    def setup_stub_app(self):
        """Set up stub app for all tests in this class."""
        self.stub_app = start_forge_stub_app()

    @pytest.mark.asyncio
    async def test_llm_receives_existing_field_names_in_prompt(self):
        """The LLM should receive existing field names to preserve in the prompt."""
        actions_by_task = {
            "task_1": [
                {"action_type": "input_text", "text": "john", "intention": "Enter username", "action_id": "act_1"},
                {"action_type": "input_text", "text": "pass", "intention": "Enter password", "action_id": "act_2"},
            ],
            "task_2": [
                {"action_type": "input_text", "text": "new", "intention": "Enter new field", "action_id": "act_3"},
            ],
        }
        existing_field_assignments = {
            1: "preserved_username",
            2: "preserved_password",
            # Action 3 has no existing field - needs new name
        }

        # SKY-8965 Phase 2: no LLM mock needed — deterministic picker handles
        # field-name assignment. Existing field assignments are preserved by the
        # picker's "existing_assignment" rule (highest priority).
        schema_code, field_mappings = await generate_workflow_parameters_schema(
            actions_by_task, existing_field_assignments
        )

        # Verify existing field names are preserved by the deterministic picker
        assert field_mappings["task_1:act_1"] == "preserved_username"
        assert field_mappings["task_1:act_2"] == "preserved_password"
        # New action gets a deterministic name from its intention ("Enter new field")
        assert field_mappings["task_2:act_3"] == "enter_new_field"


class TestEndToEndFieldPreservation:
    """
    End-to-end test simulating the real scenario:
    1. Workflow has a login block with cached code using field names
    2. User adds a new block
    3. Schema is regenerated
    4. Login block's field names should be preserved
    """

    @pytest.fixture(autouse=True)
    def setup_stub_app(self):
        """Set up stub app for all tests in this class."""
        self.stub_app = start_forge_stub_app()

    @pytest.mark.asyncio
    async def test_adding_new_block_preserves_existing_block_field_names(self):
        """
        Simulates: User has workflow with login block, adds a new block.
        The login block's field names should be preserved in the regenerated schema.
        """
        # Existing blocks (login was already there)
        blocks = [
            {"block_type": "login", "label": "login_block", "task_id": "task_1"},
            {"block_type": "task", "label": "new_block", "task_id": "task_2"},  # Newly added
        ]

        # Actions from both blocks
        actions_by_task = {
            "task_1": [
                {
                    "action_type": "input_text",
                    "text": "john@example.com",
                    "intention": "Enter email",
                    "action_id": "act_1",
                },
                {"action_type": "input_text", "text": "secret123", "intention": "Enter password", "action_id": "act_2"},
            ],
            "task_2": [
                {
                    "action_type": "input_text",
                    "text": "Acme Inc",
                    "intention": "Enter company name",
                    "action_id": "act_3",
                },
            ],
        }

        # Cached blocks - login_block has existing field names
        cached_blocks = {
            "login_block": ScriptBlockSource(
                label="login_block",
                code="""
@skyvern.cached(cache_key='login_block')
async def login_block(page: SkyvernPage, context: RunContext):
    await page.fill(
        selector='xpath=//input[@id="email"]',
        value=context.parameters['user_email'],
    )
    await page.fill(
        selector='xpath=//input[@id="password"]',
        value=context.parameters['user_password'],
    )
""",
                run_signature="await skyvern.login(...)",
                workflow_run_id="wr_123",
                workflow_run_block_id="wrb_123",
                input_fields=["user_email", "user_password"],  # These must be preserved!
            ),
            # new_block is not in cached_blocks - it's brand new
        }

        # Only the new block is "updated" (actually new)
        updated_block_labels: set[str] = set()  # login_block is NOT updated

        # Step 1: Build existing field assignments
        existing_field_assignments = _build_existing_field_assignments(
            blocks, actions_by_task, cached_blocks, updated_block_labels
        )

        # Verify login block fields are identified for preservation
        assert existing_field_assignments == {
            1: "user_email",
            2: "user_password",
            # Action 3 has no existing field (new block)
        }

        # Step 2: SKY-8965 Phase 2 — deterministic picker preserves existing
        # field names and assigns new ones from intention.
        schema_code, field_mappings = await generate_workflow_parameters_schema(
            actions_by_task, existing_field_assignments
        )

        # Verify field mappings preserve the original names via "existing_assignment" rule
        assert field_mappings["task_1:act_1"] == "user_email", "Login block email field should be preserved"
        assert field_mappings["task_1:act_2"] == "user_password", "Login block password field should be preserved"

        # Verify schema code contains preserved field names
        assert "user_email" in schema_code
        assert "user_password" in schema_code

        # New block gets a deterministic name from its intention ("Enter company name")
        assert field_mappings["task_2:act_3"] == "enter_company_name"
        assert "enter_company_name" in schema_code

        # The cached login block code references context.parameters['user_email']
        # and context.parameters['user_password'], which now match the schema!
        cached_code = cached_blocks["login_block"].code
        assert "user_email" in cached_code
        assert "user_password" in cached_code
