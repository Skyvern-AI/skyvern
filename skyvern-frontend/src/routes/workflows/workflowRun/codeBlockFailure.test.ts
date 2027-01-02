import { describe, expect, test } from "vitest";

import { ActionTypes, Status, type ActionsApiResponse } from "@/api/types";

import type {
  WorkflowRunBlock,
  WorkflowRunTimelineItem,
} from "../types/workflowRunTypes";
import {
  describeCodeBlockFailure,
  failingCodeLineFromActions,
  findRunCodeBlockFailure,
} from "./codeBlockFailure";

type FailedBlock = Pick<
  WorkflowRunBlock,
  "block_type" | "failure_reason" | "error_codes" | "actions" | "output"
>;

function block(overrides: Partial<FailedBlock> = {}): FailedBlock {
  return {
    block_type: "code",
    failure_reason: null,
    error_codes: null,
    actions: null,
    output: null,
    ...overrides,
  };
}

function failedAction(codeLine: number | null): ActionsApiResponse {
  return {
    action_id: `act_${codeLine ?? "none"}`,
    action_type: ActionTypes.NullAction,
    status: Status.Failed,
    task_id: null,
    step_id: null,
    step_order: null,
    action_order: 0,
    confidence_float: null,
    description: null,
    reasoning: null,
    intention: null,
    response: null,
    created_by: null,
    text: null,
    output: codeLine === null ? null : { code_line: codeLine },
  };
}

function timelineBlock(
  overrides: Partial<WorkflowRunBlock>,
): WorkflowRunTimelineItem {
  const failureBlock = {
    ...block(overrides),
    workflow_run_block_id: overrides.workflow_run_block_id ?? "wrb_code",
    continue_on_failure: overrides.continue_on_failure ?? false,
  } as WorkflowRunBlock;
  return {
    type: "block",
    block: failureBlock,
    children: [],
    thought: null,
    created_at: "2026-01-01T00:00:00Z",
    modified_at: "2026-01-01T00:00:00Z",
  };
}

describe("describeCodeBlockFailure", () => {
  test("returns null for blocks that are not code blocks", () => {
    expect(
      describeCodeBlockFailure(
        block({ block_type: "task", failure_reason: "task block failed" }),
      ),
    ).toBeNull();
  });

  test("returns null when there is nothing to classify", () => {
    expect(describeCodeBlockFailure(block())).toBeNull();
  });

  test("treats a sandbox fault as a retry, never a code fix", () => {
    const failure = describeCodeBlockFailure(
      block({
        error_codes: ["runner_unavailable"],
        failure_reason: "Secure CodeBlock runner is unavailable. Please retry.",
      }),
    );
    expect(failure).toMatchObject({
      kind: "infrastructure",
      code: "runner_unavailable",
      recovery: "retry",
    });
  });

  test.each([
    "busy",
    "code_block_browser_not_acquired",
    "code_block_browser_access_refused",
    "code_block_browser_capture_failed",
  ])("%s is an infrastructure state, not a code defect", (code) => {
    expect(
      describeCodeBlockFailure(block({ error_codes: [code] })),
    ).toMatchObject({ kind: "infrastructure", recovery: "retry" });
  });

  test("treats an input reassembly memory limit as a retry, not a code fix", () => {
    expect(
      describeCodeBlockFailure(
        block({ error_codes: ["parameter_reassembly_memory_limit_exceeded"] }),
      ),
    ).toMatchObject({
      kind: "infrastructure",
      code: "parameter_reassembly_memory_limit_exceeded",
      recovery: "retry",
      guidance: expect.stringContaining("earlier block pass in less data"),
    });
  });

  test("keeps a code memory limit repairable", () => {
    expect(
      describeCodeBlockFailure(
        block({ error_codes: ["memory_limit_exceeded"] }),
      ),
    ).toMatchObject({
      kind: "limit",
      code: "memory_limit_exceeded",
      recovery: "fix",
      guidance: expect.stringContaining("smaller batches"),
    });
  });

  test("leads with the code's own message when the run recorded it", () => {
    const failure = describeCodeBlockFailure(
      block({
        error_codes: ["user_code_error"],
        failure_reason:
          "CodeBlock failed with ValueError at line 4: Could not find the expiration input.",
        output: {
          code_failure: {
            exception_class: "ValueError",
            message: "Could not find the expiration input.",
            line: 4,
            source_line:
              'raise ValueError("Could not find the expiration input.")',
          },
        },
      }),
    );
    expect(failure).toMatchObject({
      kind: "user-code",
      title: "Could not find the expiration input.",
      exceptionClass: "ValueError",
      line: 4,
      sourceLine: 'raise ValueError("Could not find the expiration input.")',
      recovery: "fix",
    });
  });

  test("an older row without recorded facts shows the template title, never a message parsed from the reason", () => {
    const failure = describeCodeBlockFailure(
      block({
        error_codes: ["user_code_error"],
        failure_reason:
          "CodeBlock failed with NameError at line 6: name 'min' is not defined.",
      }),
    );
    expect(failure).toMatchObject({
      kind: "user-code",
      title: "The block's code raised an error",
      message: null,
      exceptionClass: "NameError",
      line: 6,
      recovery: "fix",
    });
    expect(failure?.title).not.toContain("min");
  });

  test("an empty recorded message falls back to the template title", () => {
    for (const message of ["", "   ", null]) {
      expect(
        describeCodeBlockFailure(
          block({
            error_codes: ["user_code_error"],
            failure_reason: "CodeBlock failed with ValueError at line 2.",
            output: {
              code_failure: { exception_class: "ValueError", message, line: 2 },
            },
          }),
        )?.title,
      ).toBe("The block's code raised an error");
    }
  });

  test.each([
    ["insecure_code_detected", "a runner refusal"],
    ["unsupported_page_operation", "a runner refusal"],
    ["unsupported_skyvern_helper", "a runner refusal"],
    ["user_code_error", "a class-less inline raise"],
  ])(
    "%s keeps its template title for %s, even with a recorded message",
    (code) => {
      const failure = describeCodeBlockFailure(
        block({
          error_codes: [code],
          failure_reason:
            "CodeBlock failed at line 3: page.evaluate is blocked.",
          output: {
            code_failure: {
              exception_class: null,
              message: "page.evaluate is blocked.",
              line: 3,
            },
          },
        }),
      );
      expect(failure?.title).not.toBe("page.evaluate is blocked.");
      expect(failure?.message).toBe("page.evaluate is blocked.");
    },
  );

  test("a browser failure keeps its plain title even with a recorded message", () => {
    expect(
      describeCodeBlockFailure(
        block({
          error_codes: ["browser_operation_failed"],
          failure_reason:
            "CodeBlock failed because a browser operation failed at line 3: Timeout 3000ms exceeded.",
          output: {
            code_failure: {
              exception_class: null,
              message: "Timeout 3000ms exceeded.",
              line: 3,
            },
          },
        }),
      )?.title,
    ).toBe("A browser operation did not finish within 3 seconds");
  });

  test("every fix or either guidance points to Fix with Ember, never to editing code", () => {
    const failures = [
      ...[
        "user_code_error",
        "insecure_code_detected",
        "unsupported_page_operation",
        "page_operation_limit_exceeded",
        "unsupported_skyvern_helper",
        "browser_operation_failed",
        "timeout",
        "output_limit_exceeded",
        "result_limit_exceeded",
        "memory_limit_exceeded",
        "parameter_limit_exceeded",
        "unspecified",
      ].map((code) =>
        describeCodeBlockFailure(
          block({ error_codes: [code], failure_reason: "failed" }),
        ),
      ),
      ...[
        "codeblock.page_operation_broker.PageOperationLimitExceeded",
        "codeblock.page_operation_broker.HandleLimitExceeded",
        "codeblock.page_operation_broker.ArgumentLimitExceeded",
        "codeblock.page_operation_broker.BlockedEgressError",
      ].map((runnerClass) =>
        describeCodeBlockFailure(
          block({
            error_codes: ["unsupported_page_operation"],
            failure_reason: "denied",
            output: { runner_exception_class: runnerClass },
          }),
        ),
      ),
      describeCodeBlockFailure(
        block({
          failure_reason:
            "Failed to execute code block. Reason: ErrorCode is not declared in the effective error_code_mapping",
        }),
      ),
    ];
    for (const failure of failures) {
      expect(failure?.recovery).not.toBe("retry");
      expect(failure?.guidance).toContain("Fix with Ember");
      expect(failure?.guidance).not.toMatch(
        /open the block|fix the line|your code|\b(edit|rewrite)\b/i,
      );
    }
  });

  test("a page failure reads as a browser problem, not a code defect", () => {
    expect(
      describeCodeBlockFailure(
        block({
          error_codes: [
            "browser_operation_failed",
            "net::ERR_CONNECTION_CLOSED",
          ],
          failure_reason:
            "CodeBlock failed because a browser operation failed at line 12: net::ERR_CONNECTION_CLOSED",
        }),
      ),
    ).toMatchObject({
      kind: "browser",
      code: "browser_operation_failed",
      line: 12,
      recovery: "either",
    });
  });

  test("prefers the workflow's declared code over the transport code", () => {
    const failure = describeCodeBlockFailure(
      block({
        error_codes: ["user_code_error", "no_tables_available"],
        failure_reason: "No tables were available at the requested time.",
      }),
    );
    expect(failure).toMatchObject({
      kind: "declared",
      code: "no_tables_available",
      title: 'The workflow reported "no_tables_available"',
      recovery: "retry",
    });
  });

  test("does not treat an unmapped runner code as workflow-declared", () => {
    const failure = describeCodeBlockFailure(
      block({
        error_codes: ["future_runner_error"],
        failure_reason: "The code block runner reported a new failure.",
        output: {
          errors: [{ error_code: "future_runner_error" }],
        },
      }),
    );
    expect(failure).toMatchObject({
      kind: "user-code",
      code: "future_runner_error",
      title: "The code block failed",
      recovery: "either",
    });
  });

  test("does not treat two unknown runner codes as workflow-declared", () => {
    const failure = describeCodeBlockFailure(
      block({
        error_codes: ["future_runner_error", "another_runner_error"],
        failure_reason: "The code block runner reported a new failure.",
      }),
    );
    expect(failure).toMatchObject({
      kind: "user-code",
      code: "future_runner_error",
      title: "The code block failed",
      recovery: "either",
    });
  });

  test("uses the backend error type for an inline declared code", () => {
    const failure = describeCodeBlockFailure(
      block({
        error_codes: ["no_tables_available"],
        failure_reason: "No tables were available at the requested time.",
        output: {
          errors: [
            {
              error_code: "no_tables_available",
              error_type: "USER_DEFINED_ERROR",
            },
          ],
        },
      }),
    );
    expect(failure).toMatchObject({
      kind: "declared",
      code: "no_tables_available",
      title: 'The workflow reported "no_tables_available"',
      recovery: "retry",
    });
  });

  test("keeps the code-specific title when the reason names an exception", () => {
    const failure = describeCodeBlockFailure(
      block({
        error_codes: ["insecure_code_detected"],
        failure_reason:
          "CodeBlock failed with InsecureCodeError at line 4: blocked operation.",
      }),
    );
    expect(failure).toMatchObject({
      title: "The code used a blocked operation",
      exceptionClass: "InsecureCodeError",
      line: 4,
    });
  });

  test("classifies the inline engine's prose when no error code is persisted", () => {
    expect(
      describeCodeBlockFailure(
        block({
          failure_reason:
            "Failed to execute code block. Reason: TimeoutError: code block exceeded 300 seconds",
        }),
      ),
    ).toMatchObject({ kind: "limit", code: "timeout" });
  });

  test("keeps a named user exception ahead of infrastructure wording", () => {
    expect(
      describeCodeBlockFailure(
        block({
          failure_reason:
            "Failed to execute code block. Reason: RuntimeError: browser disconnected while polling",
        }),
      ),
    ).toMatchObject({
      kind: "user-code",
      exceptionClass: "RuntimeError",
      recovery: "fix",
    });
  });

  test("calls out an ErrorCode that is missing from the mapping", () => {
    const failure = describeCodeBlockFailure(
      block({
        failure_reason:
          "Failed to execute code block. Reason: ErrorCode is not declared in the effective error_code_mapping",
      }),
    );
    expect(failure).toMatchObject({
      kind: "user-code",
      title: "The block raised an undeclared error code",
      recovery: "fix",
    });
    expect(failure?.guidance).toContain("error code mapping");
  });

  test("names the exception behind a redacted inline failure reason", () => {
    expect(
      describeCodeBlockFailure(
        block({
          failure_reason:
            "Failed to execute code block. Reason: SyntaxError: invalid syntax",
        }),
      ),
    ).toMatchObject({
      kind: "user-code",
      exceptionClass: "SyntaxError",
    });
  });

  test("a machinery failure inside Skyvern is never the block's own raise", () => {
    for (const exception of ["KeyError", "TimeoutError"]) {
      const failure = describeCodeBlockFailure(
        block({
          failure_reason: `CodeBlock failed with ${exception} inside Skyvern while running line 3.`,
        }),
      );
      expect(failure).toMatchObject({
        kind: "infrastructure",
        code: null,
        line: 3,
        recovery: "retry",
      });
      expect(failure?.title).not.toContain("raised");
    }
  });

  test("a user exception whose message mimics the machinery wording stays a user-code failure", () => {
    const failure = describeCodeBlockFailure(
      block({
        failure_reason:
          "Failed to execute code block. Reason: ValueError: failed inside Skyvern while running line 999",
        actions: [failedAction(3)],
      }),
    );
    expect(failure).toMatchObject({ kind: "user-code", code: null, line: 3 });
    expect(failure?.recovery).not.toBe("retry");
  });

  test("falls back to the failing action's line when the reason has none", () => {
    expect(
      describeCodeBlockFailure(
        block({
          failure_reason: "Failed to execute code block.",
          actions: [failedAction(null), failedAction(9)],
        }),
      )?.line,
    ).toBe(9);
  });
});

describe("failingCodeLineFromActions", () => {
  test("takes the first failed action carrying a line", () => {
    expect(failingCodeLineFromActions([failedAction(4), failedAction(7)])).toBe(
      4,
    );
  });

  test("returns null without actions", () => {
    expect(failingCodeLineFromActions(null)).toBeNull();
  });
});

describe("findRunCodeBlockFailure", () => {
  test("skips continued blocks when multiple blocks share the run reason", () => {
    const reason = "Failed to execute code block.";
    const timeline = [
      timelineBlock({
        workflow_run_block_id: "wrb_continued",
        failure_reason: reason,
        error_codes: ["runner_unavailable"],
        continue_on_failure: true,
      }),
      timelineBlock({
        workflow_run_block_id: "wrb_culprit",
        failure_reason: reason,
        error_codes: ["user_code_error"],
      }),
    ];

    expect(findRunCodeBlockFailure(reason, timeline)).toMatchObject({
      code: "user_code_error",
      recovery: "fix",
    });
  });

  test("prefers a body failure over a later finally failure", () => {
    const reason = "Failed to execute code block.";
    const timeline = [
      timelineBlock({
        workflow_run_block_id: "wrb_finally",
        label: "cleanup",
        failure_reason: reason,
        error_codes: ["runner_unavailable"],
      }),
      timelineBlock({
        workflow_run_block_id: "wrb_culprit",
        label: "body",
        failure_reason: reason,
        error_codes: ["user_code_error"],
      }),
    ];

    expect(findRunCodeBlockFailure(reason, timeline, "cleanup")).toMatchObject({
      code: "user_code_error",
      recovery: "fix",
    });
  });

  test("uses the finally failure when it is the only matching culprit", () => {
    const reason = "Code block runner is unavailable.";
    const timeline = [
      timelineBlock({
        workflow_run_block_id: "wrb_finally",
        label: "cleanup",
        failure_reason: reason,
        error_codes: ["runner_unavailable"],
      }),
    ];

    expect(findRunCodeBlockFailure(reason, timeline, "cleanup")).toMatchObject({
      code: "runner_unavailable",
      recovery: "retry",
    });
  });
});

describe("guard denials under unsupported_page_operation", () => {
  // All six guards report the same error code, so the code alone cannot pick the remedy.
  // The regression these guard against: telling someone who exhausted the per-run operation
  // budget, or who navigated somewhere refused, to "use a supported page method" instead.
  const denial = (exceptionClass: string | null): FailedBlock =>
    block({
      error_codes: ["unsupported_page_operation"],
      failure_reason:
        "Browser operation failed while running CodeBlock: denied at line 4",
      output:
        exceptionClass === null
          ? { status: "failed" }
          : { status: "failed", runner_exception_class: exceptionClass },
    });

  test("a quota breach and an egress block get different remedies", () => {
    const quota = describeCodeBlockFailure(
      denial("codeblock.page_operation_broker.PageOperationLimitExceeded"),
    );
    const egress = describeCodeBlockFailure(
      denial("codeblock.page_operation_broker.BlockedEgressError"),
    );

    expect(quota?.title).not.toBe(egress?.title);
    expect(quota?.guidance).not.toBe(egress?.guidance);
    // Neither may keep telling the user the method was the problem.
    expect(quota?.guidance).not.toMatch(/supported page method/i);
    expect(egress?.guidance).not.toMatch(/supported page method/i);
    expect(quota?.guidance).toMatch(/split the work|narrow/i);
    expect(egress?.guidance).toMatch(/url|destination/i);

    const typedQuota = describeCodeBlockFailure(
      block({
        error_codes: ["page_operation_limit_exceeded"],
        failure_reason:
          "CodeBlock reached its limit of 1000 browser operations at line 4.",
        output: {
          status: "failed",
          runner_exception_class:
            "codeblock.page_operation_broker.PageOperationLimitExceeded",
        },
      }),
    );
    expect(typedQuota?.code).toBe("page_operation_limit_exceeded");
    expect(typedQuota?.title).toBe(quota?.title);
  });

  test("a handle-table breach is told apart from the operation quota", () => {
    const handles = describeCodeBlockFailure(
      denial("codeblock.page_operation_broker.HandleLimitExceeded"),
    );
    const quota = describeCodeBlockFailure(
      denial("codeblock.page_operation_broker.PageOperationLimitExceeded"),
    );

    expect(handles?.kind).toBe("limit");
    expect(handles?.title).not.toBe(quota?.title);
    expect(handles?.guidance).not.toMatch(/supported page method/i);
    expect(handles?.guidance).toMatch(/browser (elements|objects)|handles/i);
  });

  test("an unrecognised or absent class still falls back to the generic denial", () => {
    for (const value of [
      null,
      "codeblock.page_operation_broker.SomethingNew",
    ]) {
      const failure = describeCodeBlockFailure(denial(value));
      expect(failure?.code).toBe("unsupported_page_operation");
      expect(failure?.title).toBe(
        "The code called an unsupported browser operation",
      );
    }
  });

  test("a declared workflow error still outranks the guard class", () => {
    const failure = describeCodeBlockFailure(
      block({
        error_codes: ["unsupported_page_operation", "no_tables_available"],
        failure_reason: "denied",
        output: {
          status: "failed",
          runner_exception_class:
            "codeblock.page_operation_broker.BlockedEgressError",
          errors: [
            {
              error_type: "USER_DEFINED_ERROR",
              error_code: "no_tables_available",
              reasoning: "denied",
            },
          ],
        },
      }),
    );
    expect(failure?.code).toBe("no_tables_available");
  });
});

describe("Playwright operation timeouts", () => {
  const PAGE_LOAD = "Page.goto: Timeout 30000ms exceeded";

  test("a secure-runner page-load timeout names the slow page, not a blocked browser", () => {
    const failure = describeCodeBlockFailure(
      block({
        error_codes: ["browser_operation_failed"],
        failure_reason: `CodeBlock failed because a browser operation failed at line 22: ${PAGE_LOAD}`,
      }),
    );
    expect(failure).toMatchObject({
      kind: "browser",
      code: "browser_operation_failed",
      title: "A page took more than 30 seconds to load",
      line: 22,
      recovery: "either",
    });
    expect(failure?.guidance).toContain("smaller batches");
  });

  test("an inline-engine page-load timeout is not reported as the block running out of time", () => {
    expect(
      describeCodeBlockFailure(
        block({
          failure_reason: `Failed to execute code block. Reason: TimeoutError: ${PAGE_LOAD}`,
        }),
      ),
    ).toMatchObject({
      kind: "browser",
      title: "A page took more than 30 seconds to load",
    });
  });

  test("the block's own time limit keeps the time-limit state and suggests smaller batches", () => {
    const failure = describeCodeBlockFailure(
      block({
        error_codes: ["timeout"],
        failure_reason: "CodeBlock execution timed out.",
      }),
    );
    expect(failure).toMatchObject({
      kind: "limit",
      title: "The code block ran out of time",
    });
    expect(failure?.guidance).toContain("smaller batches");
  });

  test("a click timeout names the click and a covering element, in whole units", () => {
    const failure = describeCodeBlockFailure(
      block({
        error_codes: ["browser_operation_failed"],
        failure_reason:
          "CodeBlock failed because a browser operation failed at line 9: Locator.click: Timeout 1000ms exceeded",
      }),
    );
    expect(failure?.title).toBe(
      "A click on the page did not go through within 1 second",
    );
    expect(failure?.guidance).toMatch(/covering/);
    expect(failure?.guidance).toContain("Fix with Ember");
  });

  test("a bare Playwright waiter timeout is an operation timeout on both engines", () => {
    for (const failure_reason of [
      "CodeBlock failed because a browser operation failed at line 7: Timeout 30000ms exceeded.",
      "Failed to execute code block. Reason: TimeoutError: Timeout 30000ms exceeded.",
    ]) {
      expect(describeCodeBlockFailure(block({ failure_reason }))).toMatchObject(
        {
          kind: "browser",
          title: "A browser operation did not finish within 30 seconds",
        },
      );
    }
  });

  test("a declared workflow error keeps its heading and retry even when it quotes a timeout", () => {
    expect(
      describeCodeBlockFailure(
        block({
          error_codes: ["browser_operation_failed"],
          failure_reason: `Gave up: ${PAGE_LOAD}`,
          output: {
            errors: [
              {
                error_type: "USER_DEFINED_ERROR",
                error_code: "browser_operation_failed",
              },
            ],
          },
        }),
      ),
    ).toMatchObject({
      kind: "declared",
      title: 'The workflow reported "browser_operation_failed"',
      recovery: "retry",
    });
  });

  test("a code block whose AI fallback also failed is still the run's failure", () => {
    const codeReason = `CodeBlock failed because a browser operation failed at line 22: ${PAGE_LOAD}`;
    const blockReason = `${codeReason}\nAI fallback: The run reached its maximum step budget.`;
    const codeItem = timelineBlock({
      workflow_run_block_id: "wrb_code",
      failure_reason: blockReason,
      error_codes: ["browser_operation_failed"],
    });
    const fallback = timelineBlock({
      workflow_run_block_id: "wrb_fallback",
      failure_reason: "The run reached its maximum step budget.",
    });
    const timeline = [
      {
        ...codeItem,
        children: [
          {
            ...fallback,
            block: { ...fallback.block, block_type: "task" },
          } as WorkflowRunTimelineItem,
        ],
      } as WorkflowRunTimelineItem,
    ];

    expect(
      findRunCodeBlockFailure(
        `code block failed. failure reason: ${blockReason}`,
        timeline,
      ),
    ).toMatchObject({
      workflowRunBlockId: "wrb_code",
      title: "A page took more than 30 seconds to load",
    });
  });
});
