"""Tests that nested for-loop child blocks are recursively tracked for caching.

When a ForLoopBlock completes, ALL descendant blocks (not just direct children)
that are cacheable and not yet cached should be added to blocks_to_update.

This is critical for workflows which have double-nested for-loops:
  loop → inner_loop → download_files (file_download)

Without recursive tracking, the inner for-loop's children never get cached
script functions, and every iteration runs the full AI agent loop.

Ref: SKY-8684
"""

from datetime import datetime, timezone

from skyvern.forge.sdk.workflow.models.block import (
    ExtractionBlock,
    FileDownloadBlock,
    ForLoopBlock,
    NavigationBlock,
    UrlBlock,
)
from skyvern.forge.sdk.workflow.models.parameter import OutputParameter
from skyvern.forge.sdk.workflow.service import (
    _collect_uncached_loop_children,
)


def _make_output_param(label: str) -> OutputParameter:
    now = datetime.now(tz=timezone.utc)
    return OutputParameter(
        key=f"{label}_output",
        parameter_type="output",
        output_parameter_id=f"op_{label}",
        workflow_id="wf_test",
        created_at=now,
        modified_at=now,
    )


# ---------------------------------------------------------------------------
# Part 2: Edge cases and guard conditions
# ---------------------------------------------------------------------------
class TestCollectUncachedLoopChildrenEdgeCases:
    """Edge cases: already-cached, non-cacheable types, missing labels."""

    def test_already_cached_forloop_still_recursed_into(self) -> None:
        """Even if the inner ForLoopBlock is already cached, its children should still be checked.

        The inner for-loop itself may be cached but its children may not be.
        """
        download = FileDownloadBlock(
            label="download_file",
            output_parameter=_make_output_param("download_file"),
            url="http://example.com",
            navigation_goal="Download",
        )
        inner_loop = ForLoopBlock(
            label="inner_loop",
            output_parameter=_make_output_param("inner_loop"),
            loop_blocks=[download],
        )
        outer_loop = ForLoopBlock(
            label="outer_loop",
            output_parameter=_make_output_param("outer_loop"),
            loop_blocks=[inner_loop],
        )

        # inner_loop is cached, but download_file is NOT
        script_blocks_by_label = {"inner_loop": object()}
        result: set[str] = set()
        _collect_uncached_loop_children(outer_loop, script_blocks_by_label, result)

        # download_file should still be collected even though its parent for-loop is cached
        assert result == {"download_file"}


# ---------------------------------------------------------------------------
# Part 3: Proof tests — recreate real-world workflow structures
# These prove the fix works for production workflow patterns we identified.
# ---------------------------------------------------------------------------
class TestProductionWorkflowProof:
    """Recreate production workflow block structures from investigation.

    These tests use representative block labels and types to prove
    the recursive fix handles each workflow correctly. If these pass, we have
    confidence the fix will work in production.
    """

    def test_pagination_download_loop(self) -> None:
        """Pagination + download nested loop pattern (SKY-8684).

        Structure:
          3: pagination_loop_starts (for_loop)
             ├── Extract_documents (extraction)
             ├── get_current_url (extraction)
             ├── document_navigation_loop (for_loop)      ← NESTED
             │   ├── navigate_to_document (navigation)
             │   ├── download (file_download)
             │   └── go_back (goto_url)                   ← NOT cacheable
             └── navigate_table_pagination (navigation)
        """
        nav_doc = NavigationBlock(
            label="navigate_to_document",
            output_parameter=_make_output_param("navigate_to_document"),
            url="{{url}}",
            navigation_goal="Navigate to document",
        )
        download = FileDownloadBlock(
            label="download",
            output_parameter=_make_output_param("download"),
            url="{{url}}",
            navigation_goal="Download",
        )
        # goto_url (UrlBlock) is NOT in BLOCK_TYPES_THAT_SHOULD_BE_CACHED
        go_back = UrlBlock(
            label="go_back",
            output_parameter=_make_output_param("go_back"),
            url="{{url}}",
        )
        inner_loop = ForLoopBlock(
            label="document_navigation_loop",
            output_parameter=_make_output_param("document_navigation_loop"),
            loop_blocks=[nav_doc, download, go_back],
        )

        extract_docs = ExtractionBlock(
            label="Extract_documents",
            output_parameter=_make_output_param("Extract_documents"),
            data_extraction_goal="Extract documents",
        )
        get_url = ExtractionBlock(
            label="get_current_url",
            output_parameter=_make_output_param("get_current_url"),
            data_extraction_goal="Get current URL",
        )
        nav_page = NavigationBlock(
            label="navigate_table_pagination",
            output_parameter=_make_output_param("navigate_table_pagination"),
            url="{{url}}",
            navigation_goal="Next page",
        )
        outer_loop = ForLoopBlock(
            label="pagination_loop_starts",
            output_parameter=_make_output_param("pagination_loop_starts"),
            loop_blocks=[extract_docs, get_url, inner_loop, nav_page],
        )

        script_blocks_by_label: dict[str, object] = {}
        blocks_to_update: set[str] = set()
        _collect_uncached_loop_children(outer_loop, script_blocks_by_label, blocks_to_update)

        # go_back (goto_url) should NOT be collected — not in BLOCK_TYPES_THAT_SHOULD_BE_CACHED
        assert "go_back" not in blocks_to_update

        # All cacheable blocks should be collected
        assert blocks_to_update == {
            "Extract_documents",
            "get_current_url",
            "document_navigation_loop",
            "navigate_to_document",
            "download",
            "navigate_table_pagination",
        }
