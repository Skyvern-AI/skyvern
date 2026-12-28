import re

import pytest

from skyvern.forge.sdk.db.id import (
    ACTION_PREFIX,
    ARTIFACT_PREFIX,
    BASE_EPOCH,
    CREDENTIAL_PREFIX,
    DEBUG_SESSION_PREFIX,
    FOLDER_PREFIX,
    ORG_PREFIX,
    SEQUENCE_BITS,
    SEQUENCE_MAX,
    STEP_PREFIX,
    TASK_PREFIX,
    TASK_V2_ID,
    THOUGHT_ID,
    TIMESTAMP_BITS,
    TOTP_CODE_PREFIX,
    USER_PREFIX,
    VERSION_BITS,
    WORKER_ID_BITS,
    WORKFLOW_PREFIX,
    WORKFLOW_RUN_BLOCK_PREFIX,
    WORKFLOW_RUN_PREFIX,
    _mask_shift,
    current_time_ms,
    generate_action_id,
    generate_artifact_id,
    generate_credential_id,
    generate_debug_session_id,
    generate_folder_id,
    generate_id,
    generate_org_id,
    generate_step_id,
    generate_task_id,
    generate_task_v2_id,
    generate_thought_id,
    generate_totp_code_id,
    generate_user_id,
    generate_workflow_id,
    generate_workflow_run_block_id,
    generate_workflow_run_id,
)


class TestConstants:
    """Tests for ID generator constants."""

    def test_base_epoch(self):
        """BASE_EPOCH should be June 20, 2022 12:00 AM UTC."""
        assert BASE_EPOCH == 1655683200

    def test_bit_allocation(self):
        """Total bits should add up to 64."""
        total_bits = TIMESTAMP_BITS + WORKER_ID_BITS + SEQUENCE_BITS + VERSION_BITS
        assert total_bits == 64

    def test_sequence_max(self):
        """SEQUENCE_MAX should be 2^10 - 1 = 1023."""
        assert SEQUENCE_MAX == 1023


class TestMaskShift:
    """Tests for the _mask_shift helper function."""

    def test_mask_shift_overflow(self):
        """Value exceeding mask bits should be truncated."""
        # value=15 (binary: 1111), mask=2 bits
        # masked: 15 & 0b11 = 3
        # shifted: 3 << 0 = 3
        result = _mask_shift(15, 2, 0)
        assert result == 3


class TestCurrentTime:
    """Tests for time-related functions."""

    def test_current_time_ms_is_integer(self):
        """current_time_ms should return an integer."""
        assert isinstance(current_time_ms(), int)


class TestGenerateId:
    """Tests for the generate_id function."""

    def test_generate_id_uniqueness(self):
        """IDs stay unique across a full randomized sequence wrap."""
        ids = [generate_id() for _ in range(SEQUENCE_MAX + 2)]
        assert len(set(ids)) == len(ids)


class TestPrefixedIdGenerators:
    """Tests for all prefixed ID generator functions."""

    @pytest.mark.parametrize(
        "generator,prefix",
        [
            (generate_workflow_id, WORKFLOW_PREFIX),
            (generate_workflow_run_id, WORKFLOW_RUN_PREFIX),
            (generate_workflow_run_block_id, WORKFLOW_RUN_BLOCK_PREFIX),
            (generate_task_id, TASK_PREFIX),
            (generate_step_id, STEP_PREFIX),
            (generate_artifact_id, ARTIFACT_PREFIX),
            (generate_user_id, USER_PREFIX),
            (generate_org_id, ORG_PREFIX),
            (generate_action_id, ACTION_PREFIX),
            (generate_task_v2_id, TASK_V2_ID),
            (generate_thought_id, THOUGHT_ID),
            (generate_totp_code_id, TOTP_CODE_PREFIX),
            (generate_credential_id, CREDENTIAL_PREFIX),
            (generate_debug_session_id, DEBUG_SESSION_PREFIX),
            (generate_folder_id, FOLDER_PREFIX),
        ],
    )
    def test_id_has_correct_prefix(self, generator, prefix):
        """Generated ID should have the correct prefix."""
        generated_id = generator()
        assert generated_id.startswith(f"{prefix}_")

    @pytest.mark.parametrize(
        "generator",
        [
            generate_workflow_id,
            generate_workflow_run_id,
            generate_task_id,
            generate_step_id,
            generate_artifact_id,
            generate_user_id,
            generate_org_id,
            generate_action_id,
        ],
    )
    def test_id_format(self, generator):
        """Generated ID should match expected format: prefix_integer."""
        generated_id = generator()
        assert re.match(r"^[a-z_]+_\d+$", generated_id)

    @pytest.mark.parametrize(
        "generator",
        [
            generate_workflow_id,
            generate_task_id,
            generate_org_id,
        ],
    )
    def test_id_uniqueness(self, generator):
        """Multiple calls should generate unique IDs."""
        ids = [generator() for _ in range(100)]
        assert len(set(ids)) == 100

    def test_different_generators_produce_different_prefixes(self):
        """Different generators should produce IDs with different prefixes."""
        task_id = generate_task_id()
        step_id = generate_step_id()
        org_id = generate_org_id()

        assert task_id.split("_")[0] != step_id.split("_")[0]
        assert task_id.split("_")[0] != org_id.split("_")[0]
        assert step_id.split("_")[0] != org_id.split("_")[0]


class TestIdExtraction:
    """Tests for extracting components from generated IDs."""

    def test_extract_numeric_part(self):
        """Should be able to extract numeric part from ID."""
        task_id = generate_task_id()
        parts = task_id.split("_")
        numeric_part = int(parts[-1])
        assert numeric_part > 0

    def test_numeric_part_is_valid_64bit(self):
        """Numeric part should be a valid 64-bit integer."""
        task_id = generate_task_id()
        numeric_part = int(task_id.split("_")[-1])
        assert numeric_part < (1 << 64)
