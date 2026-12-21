import { describe, expect, test } from "vitest";

import { pruneBlockOutput } from "./pruneBlockOutput";

const SIGNED =
  "https://bucket.example.com/file.png?X-Amz-Expires=60&X-Amz-Signature=abc";

describe("pruneBlockOutput", () => {
  test("HTTP request keeps status_code and response_body only", () => {
    const pruned = pruneBlockOutput("http_request", {
      status_code: 200,
      response_body: { ok: true },
      response_headers: { "content-type": "application/json" },
      request_method: "GET",
      request_url: "https://api.example.com",
    });
    expect(pruned.rows.map(([key]) => key)).toEqual([
      "status_code",
      "response_body",
    ]);
  });

  test("task-shaped blocks keep extracted information, failure reason and files", () => {
    for (const type of [
      "task",
      "navigation",
      "extraction",
      "validation",
      "action",
      "computer_use",
    ]) {
      const pruned = pruneBlockOutput(type, {
        task_id: "tsk_1",
        status: "completed",
        extracted_information: { total: 3 },
        failure_reason: null,
        errors: [],
        failure_category: null,
        downloaded_files: [{ url: SIGNED, filename: "a.pdf" }],
        task_screenshots: [SIGNED],
        task_screenshot_artifact_ids: ["a_1"],
      });
      expect(pruned.rows).toEqual([
        ["extracted_information", { total: 3 }],
        ["downloaded_files", [{ filename: "a.pdf" }]],
      ]);
    }
  });

  test("conditional keeps branch_taken only", () => {
    const pruned = pruneBlockOutput("conditional", {
      branch_taken: "send_email",
      branch_id: "b_1",
      criteria_expression: "{{ x }}",
      evaluations: [{ result: true }],
      llm_response: "yes",
    });
    expect(pruned.rows).toEqual([["branch_taken", "send_email"]]);
  });

  test("Google Sheets write keeps rows written and range; read keeps a row count", () => {
    expect(
      pruneBlockOutput("google_sheets_write", {
        spreadsheet_id: "sheet_1",
        write_mode: "append",
        rows_written: 4,
        updated_range: "Sheet1!A2:C5",
        response: { raw: true },
      }).rows,
    ).toEqual([
      ["rows_written", 4],
      ["updated_range", "Sheet1!A2:C5"],
    ]);
    expect(
      pruneBlockOutput("google_sheets_read", {
        spreadsheet_id: "sheet_1",
        values: [["a"], ["b"]],
        rows: [{ a: 1 }, { a: 2 }, { a: 3 }],
      }).rows,
    ).toEqual([["row_count", 3]]);
  });

  test("code and unknown types show as-is, minus plumbing and empties", () => {
    expect(
      pruneBlockOutput("code", { stars: 0, ok: false, note: "", list: [] })
        .rows,
    ).toEqual([
      ["stars", 0],
      ["ok", false],
    ]);
    expect(pruneBlockOutput(undefined, "plain").rows).toEqual([
      ["value", "plain"],
    ]);
  });

  test("an unknown type falls back to shape detection", () => {
    expect(
      pruneBlockOutput(undefined, {
        status_code: 404,
        response_body: "missing",
        response_headers: {},
      }).rows.map(([key]) => key),
    ).toEqual(["status_code", "response_body"]);
    expect(
      pruneBlockOutput(undefined, { branch_taken: "a", branch_index: 0 }).rows,
    ).toEqual([["branch_taken", "a"]]);
  });

  test("a nested workflow run prunes its blocks by shape, not by a parent block of the same label", () => {
    const pruned = pruneBlockOutput(
      "workflow_trigger",
      {
        workflow_run_id: "wr_child",
        workflow_permanent_id: "wpid_child",
        status: "completed",
        outputs: {
          fetch_output: { status_code: 200, response_body: "ok", headers: {} },
          empty_output: null,
        },
      },
      new Map([["fetch", "google_sheets_read"]]),
    );
    expect(pruned.rows).toEqual([]);
    expect(pruned.groups).toEqual([
      {
        title: "fetch",
        output: {
          rows: [
            ["status_code", 200],
            ["response_body", "ok"],
          ],
          groups: [],
        },
      },
    ]);
  });

  test("a loop groups by iteration, then by inner block, each pruned by its own type", () => {
    const pruned = pruneBlockOutput(
      "for_loop",
      [
        [
          {
            loop_value: "first-value",
            output_parameter: {
              key: "check_output",
              output_parameter_id: "op",
            },
            output_value: { branch_taken: "yes", evaluations: [] },
          },
        ],
        [
          {
            loop_value: { id: 2 },
            output_parameter: { key: "check_output" },
            output_value: null,
          },
        ],
      ],
      new Map([["check", "conditional"]]),
    );
    expect(pruned.groups).toEqual([
      {
        title: "Iteration 1",
        detail: "first-value",
        output: {
          rows: [],
          groups: [
            {
              title: "check",
              output: { rows: [["branch_taken", "yes"]], groups: [] },
            },
          ],
        },
      },
    ]);
  });
});

describe("dropEmpties", () => {
  test("keeps a block's own data that looks like plumbing and array positions, and drops only empties", () => {
    const data = {
      keep: "value",
      link: SIGNED,
      token: "*****",
      page_screenshots: ["x"],
      headers: ["Name", "Total"],
      nested: { headers: { a: "b" }, empty: "", list: [] },
      sparse: [null, "second"],
      blank: [null, ""],
    };
    expect(pruneBlockOutput("code", data).rows).toEqual([
      ["keep", "value"],
      ["link", SIGNED],
      ["token", "*****"],
      ["page_screenshots", ["x"]],
      ["headers", ["Name", "Total"]],
      ["nested", { headers: { a: "b" } }],
      ["sparse", [null, "second"]],
    ]);
    expect(
      pruneBlockOutput("extraction", {
        task_id: "tsk_1",
        status: "completed",
        extracted_information: { headers: ["a"], download: SIGNED },
      }).rows,
    ).toEqual([
      ["extracted_information", { headers: ["a"], download: SIGNED }],
    ]);
  });
});
