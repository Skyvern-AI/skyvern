// @vitest-environment jsdom

import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  EMPTY_NARRATIVE,
  hydrateNarrativeFromPayload,
  type TurnNarrativeState,
} from "../narrativeState";
import { WorkflowApiResponse } from "@/routes/workflows/types/workflowTypes";
import {
  ReviewGateCard,
  getReviewGateVerdict,
  proposalUsesConnectedGmail,
} from "./ReviewGateCard";

const failedBlock = {
  workflowRunBlockId: "wrb_failed",
  label: "add_to_cart",
  blockType: "task",
  state: "failed" as const,
  lastSeenIteration: 0,
  activity: [],
  startedAt: null,
  endedAt: null,
};

const completedBlock = {
  ...failedBlock,
  workflowRunBlockId: "wrb_done",
  label: "open_page",
  state: "completed" as const,
};

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

// Radix menus open on pointerdown, not click.
function openMenu(name: string) {
  fireEvent.pointerDown(screen.getByRole("button", { name }), {
    button: 0,
    ctrlKey: false,
  });
}

const turn = (
  overrides: Partial<TurnNarrativeState> = {},
): TurnNarrativeState => ({
  ...EMPTY_NARRATIVE,
  turnId: "turn-1",
  turnIndex: 0,
  designStarted: true,
  designEnded: true,
  draft: {
    blockCount: 1,
    blockLabels: ["block_1"],
    summary: null,
  },
  proposalDisposition: "review_untested",
  terminal: "response",
  ...overrides,
});

const coveredFacts = {
  factsAvailable: true,
  authoredBlockCount: 1,
  matchingSourceBlockCount: 1,
  evaluationState: null,
  runId: "wr_1",
  runCompleted: true,
  terminalCause: null,
  blocksRunThisTurn: 1,
  ranCleanOnCurrentSource: true,
} as const;

describe("getReviewGateVerdict", () => {
  it("treats review_tested as tested when the turn's coverage facts back it", () => {
    expect(
      getReviewGateVerdict(
        turn({ proposalDisposition: "review_tested", turnFacts: coveredFacts }),
        null,
      ),
    ).toBe("tested");
  });

  it("treats auto_applicable as tested when the turn's coverage facts back it", () => {
    expect(
      getReviewGateVerdict(
        turn({
          proposalDisposition: "auto_applicable",
          turnFacts: coveredFacts,
        }),
        null,
      ),
    ).toBe("tested");
  });

  it.each(["review_tested", "auto_applicable"] as const)(
    "refuses a tested pill for %s when coverage is partial",
    (proposalDisposition) => {
      expect(
        getReviewGateVerdict(
          turn({
            proposalDisposition,
            // Partial coverage is decided by the backend, which publishes both the
            // count and the verdict it implies.
            turnFacts: {
              ...coveredFacts,
              matchingSourceBlockCount: 0,
              ranCleanOnCurrentSource: false,
            },
          }),
          null,
        ),
      ).toBe("untested");
    },
  );

  it("treats review_untested as untested", () => {
    expect(
      getReviewGateVerdict(
        turn({ proposalDisposition: "review_untested" }),
        null,
      ),
    ).toBe("untested");
  });

  it("falls back to the legacy _copilot_unvalidated marker when the turn has no disposition", () => {
    const legacyProposal = {
      _copilot_unvalidated: true,
    } as unknown as WorkflowApiResponse;
    expect(
      getReviewGateVerdict(turn({ proposalDisposition: null }), legacyProposal),
    ).toBe("untested");
  });

  it("refuses a tested pill for a legacy proposal that carries no coverage facts", () => {
    const legacyProposal = {} as unknown as WorkflowApiResponse;
    expect(
      getReviewGateVerdict(turn({ proposalDisposition: null }), legacyProposal),
    ).toBe("untested");
    expect(
      getReviewGateVerdict(
        turn({ proposalDisposition: null, turnFacts: coveredFacts }),
        legacyProposal,
      ),
    ).toBe("tested");
  });

  it("returns null with no disposition and no proposal", () => {
    expect(
      getReviewGateVerdict(turn({ proposalDisposition: null }), null),
    ).toBe(null);
  });

  it("returns null for a turn-less call, so a pending gate cannot invent a verdict", () => {
    const proposal = {} as unknown as WorkflowApiResponse;
    expect(getReviewGateVerdict(undefined, proposal)).toBe(null);
  });

  it("never reports tested for a turn with a failed test block", () => {
    const failedTurn = turn({
      proposalDisposition: "review_tested",
      turnFacts: coveredFacts,
      blocks: [failedBlock],
    });

    expect(getReviewGateVerdict(failedTurn, null)).not.toBe("tested");
  });
});

describe("ReviewGateCard — untested proposals stay actionable", () => {
  const noop = () => {};

  it("keeps Accept and Always accept enabled with an untested verdict", () => {
    render(
      <ReviewGateCard
        latestTurnCause={null}
        turn={turn({ proposalDisposition: "review_untested" })}
        pending
        verdict="untested"
        actionsEnabled
        hasProposal
        onAccept={noop}
        onAlwaysAccept={noop}
        onReject={noop}
        onReview={noop}
      />,
    );

    const accept = screen.getByRole("button", { name: /^Accept$/ });
    expect(accept.hasAttribute("disabled")).toBe(false);
    openMenu("More accept options");
    const alwaysAccept = screen.getByRole("menuitem", {
      name: /Always accept/,
    });
    expect(alwaysAccept.hasAttribute("data-disabled")).toBe(false);
  });
});

describe("ReviewGateCard — Test end-to-end recourse", () => {
  const noop = () => {};
  const TRIGGER_EMAIL = "gmail_trigger_email_unavailable";
  const ACCOUNT = "copilot_test_run_unsupported";

  it.each(["already_closed", "browser_start_capacity", "browser_not_obtained"])(
    "offers a fresh-session retry in the card body after %s",
    (cause) => {
      render(
        <ReviewGateCard
          latestTurnCause={cause}
          turn={turn({
            proposalDisposition: "review_untested",
            turnFacts: {
              factsAvailable: true,
              evaluationState: null,
              runId: null,
              runCompleted: null,
              terminalCause: cause,
              blocksRunThisTurn: null,
              ranCleanOnCurrentSource: false,
              authoredBlockCount: 0,
              matchingSourceBlockCount: 0,
            },
          })}
          pending
          verdict="untested"
          actionsEnabled
          hasProposal
          onAccept={noop}
          onAlwaysAccept={noop}
          onReject={noop}
          onReview={noop}
          onTestEndToEnd={noop}
        />,
      );

      expect(
        screen.getByRole("button", { name: "Retry in a fresh session" }),
      ).not.toBeNull();
      expect(screen.queryByRole("button", { name: "More actions" })).toBeNull();
    },
  );

  it("offers Billing instead of a fresh-session retry after credit admission refusal", () => {
    let testRuns = 0;
    render(
      <ReviewGateCard
        latestTurnCause="billing_credit_admission_refusal"
        turn={turn({
          proposalDisposition: "review_untested",
          turnFacts: {
            factsAvailable: true,
            evaluationState: null,
            runId: null,
            runCompleted: null,
            terminalCause: "billing_credit_admission_refusal",
            blocksRunThisTurn: 0,
            ranCleanOnCurrentSource: false,
            authoredBlockCount: 1,
            matchingSourceBlockCount: 0,
          },
        })}
        pending
        verdict="untested"
        actionsEnabled
        hasProposal
        onAccept={noop}
        onAlwaysAccept={noop}
        onReject={noop}
        onReview={noop}
        onTestEndToEnd={() => {
          testRuns += 1;
        }}
      />,
    );

    expect(
      screen.getByText(
        "No browser or run started because credits are exhausted.",
        { exact: false },
      ),
    ).not.toBeNull();
    expect(screen.queryByText(/browser credits/i)).toBeNull();
    const billing = screen.getByRole("link", { name: "Go to Billing" });
    expect(billing.getAttribute("href")).toBe("/billing");
    expect(screen.queryByRole("button", { name: /fresh session/i })).toBeNull();
    expect(
      screen.queryByRole("button", { name: /Test end-to-end/i }),
    ).toBeNull();
    // Test end-to-end otherwise lives in this menu, so its absence is what proves no run is offered.
    expect(screen.queryByRole("button", { name: "More actions" })).toBeNull();
    expect(testRuns).toBe(0);
  });

  it.each([
    ["a step that needs the triggering email", [TRIGGER_EMAIL], false],
    ["that step beside a refused account", [TRIGGER_EMAIL, ACCOUNT], false],
    ["a refused account alone", [ACCOUNT], true],
  ])(
    "offers Test end-to-end after %s only when that run could pass",
    (_, codes, offered) => {
      render(
        <ReviewGateCard
          latestTurnCause={null}
          turn={turn({
            blocks: codes.map((failureCode) => ({
              ...failedBlock,
              workflowRunBlockId: `wrb_${failureCode}`,
              label: failureCode,
              failureCode,
            })),
          })}
          pending
          verdict="untested"
          actionsEnabled
          hasProposal
          onAccept={noop}
          onAlwaysAccept={noop}
          onReject={noop}
          onReview={noop}
          onTestEndToEnd={noop}
        />,
      );

      expect(screen.queryByText(/Send a matching email/) === null).toBe(
        offered,
      );
      expect(
        screen.queryByRole("button", { name: "Test end-to-end" }) !== null,
      ).toBe(offered);
      expect(screen.queryByRole("button", { name: "More actions" })).toBeNull();
    },
  );

  it("ignores the owner turn's refusal when the newest turn recorded no cause", () => {
    render(
      <ReviewGateCard
        latestTurnCause={null}
        turn={turn({
          proposalDisposition: "review_untested",
          turnFacts: {
            factsAvailable: true,
            evaluationState: null,
            runId: null,
            runCompleted: null,
            terminalCause: "unsaved_browser_profile_pick",
            blocksRunThisTurn: 0,
            ranCleanOnCurrentSource: false,
            authoredBlockCount: 1,
            matchingSourceBlockCount: 0,
          },
        })}
        pending
        verdict="untested"
        actionsEnabled
        hasProposal
        onAccept={noop}
        onAlwaysAccept={noop}
        onReject={noop}
        onReview={noop}
        onTestEndToEnd={noop}
      />,
    );

    expect(screen.queryByText(/No run started/)).toBeNull();
    expect(screen.getByRole("button", { name: "More actions" })).not.toBeNull();
  });

  it("keeps Accept working on an untested proposal that never ran end-to-end", () => {
    let accepted = 0;
    render(
      <ReviewGateCard
        latestTurnCause={null}
        turn={turn({ proposalDisposition: "review_untested" })}
        pending
        verdict="untested"
        actionsEnabled
        hasProposal
        onAccept={() => {
          accepted += 1;
        }}
        onAlwaysAccept={noop}
        onReject={noop}
        onReview={noop}
        onTestEndToEnd={noop}
      />,
    );

    const accept = screen.getByRole("button", { name: /^Accept$/ });
    expect(accept.hasAttribute("disabled")).toBe(false);
    fireEvent.click(accept);
    expect(accepted).toBe(1);
  });

  it("does not claim every step was tested when one of them never ran", () => {
    render(
      <ReviewGateCard
        latestTurnCause={null}
        turn={turn({
          proposalDisposition: "review_untested",
          blocks: [
            completedBlock,
            { ...failedBlock, state: "drafted" as const },
          ],
        })}
        pending
        verdict="untested"
        actionsEnabled
        hasProposal
        onAccept={noop}
        onAlwaysAccept={noop}
        onReject={noop}
        onReview={noop}
        onTestEndToEnd={noop}
      />,
    );

    expect(screen.queryByText(/Each step was tested on its own/)).toBeNull();
  });

  it.each([false, true])(
    "warns that the run acts for real and starts it only once confirmed (Connected Gmail step: %s)",
    (usesConnectedGmail) => {
      let testRuns = 0;
      render(
        <ReviewGateCard
          usesConnectedGmail={usesConnectedGmail}
          latestTurnCause={null}
          turn={turn({ proposalDisposition: "review_untested", blocks: [] })}
          pending
          verdict="untested"
          actionsEnabled
          hasProposal
          onAccept={noop}
          onAlwaysAccept={noop}
          onReject={noop}
          onReview={noop}
          onTestEndToEnd={() => {
            testRuns += 1;
          }}
        />,
      );

      expect(screen.queryByText(/Each step was tested on its own/)).toBeNull();
      openMenu("More actions");
      fireEvent.click(
        screen.getByRole("menuitem", { name: /Test end-to-end/ }),
      );
      expect(
        screen.getByText(/performs real actions on the site/).textContent,
      ).toContain("place orders");
      // The click approves the person's Connected Gmail for this run, so the confirmation says so when a step uses it.
      expect(screen.queryByText(/this run can use it, once/) !== null).toBe(
        usesConnectedGmail,
      );
      expect(testRuns).toBe(0);
      // The confirmation replaces the row that held focus, so it takes focus itself.
      expect(document.activeElement).toBe(
        screen.getByRole("button", { name: "Run test" }),
      );

      fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
      expect(
        screen.queryByText(/performs real actions on the site/),
      ).toBeNull();
      expect(testRuns).toBe(0);
      expect(document.activeElement).toBe(
        screen.getByRole("button", { name: "More actions" }),
      );

      openMenu("More actions");
      fireEvent.click(
        screen.getByRole("menuitem", { name: /Test end-to-end/ }),
      );
      fireEvent.click(screen.getByRole("button", { name: "Run test" }));
      expect(testRuns).toBe(1);
    },
  );

  it.each([
    ["a send step", [{ block_type: "send_email", label: "send" }], true],
    [
      "an inbox read inside a loop",
      [
        {
          block_type: "for_loop",
          label: "loop",
          loop_blocks: [{ block_type: "email_inbox", label: "inbox" }],
        },
      ],
      true,
    ],
    [
      "a Gmail app action",
      [
        {
          block_type: "integration_action",
          label: "a",
          integration_id: "gmail",
        },
      ],
      true,
    ],
    [
      "a Sheets app action",
      [
        {
          block_type: "integration_action",
          label: "a",
          integration_id: "google_sheets",
        },
      ],
      false,
    ],
    ["no Gmail step", [{ block_type: "task", label: "t" }], false],
  ])(
    "names Connected Gmail in the Test confirmation for %s",
    (_, blocks, expected) => {
      const workflow = {
        workflow_definition: { blocks },
      } as unknown as WorkflowApiResponse;
      expect(proposalUsesConnectedGmail(workflow)).toBe(expected);
    },
  );

  it("moves Reject into More actions when the row is too narrow to hold both", () => {
    let reportWidth: (width: number) => void = () => {};
    vi.stubGlobal(
      "ResizeObserver",
      class {
        constructor(callback: ResizeObserverCallback) {
          reportWidth = (width) =>
            callback(
              [{ contentRect: { width } } as ResizeObserverEntry],
              this as unknown as ResizeObserver,
            );
        }
        observe() {}
        disconnect() {}
      },
    );
    let rejects = 0;
    render(
      <ReviewGateCard
        latestTurnCause={null}
        turn={turn({ proposalDisposition: "review_untested", blocks: [] })}
        pending
        verdict="untested"
        actionsEnabled
        hasProposal
        onAccept={noop}
        onAlwaysAccept={noop}
        onReject={() => {
          rejects += 1;
        }}
        onReview={noop}
        onTestEndToEnd={noop}
      />,
    );

    act(() => reportWidth(279));
    expect(screen.queryByRole("button", { name: "Reject" })).not.toBeNull();

    act(() => reportWidth(190));
    expect(screen.queryByRole("button", { name: "Reject" })).toBeNull();
    openMenu("More actions");
    fireEvent.click(screen.getByRole("menuitem", { name: "Reject" }));
    expect(rejects).toBe(1);
  });

  it("drops an open confirmation and locks More actions when the gate locks", () => {
    const gate = (failure: "reload" | null) => (
      <ReviewGateCard
        latestTurnCause={null}
        turn={turn({ proposalDisposition: "review_untested", blocks: [] })}
        pending
        verdict="untested"
        // A failed gate reaches the card with its footer shown and its actions already withheld,
        // which is the only thing that locks the row.
        actionsShown
        actionsEnabled={failure === null}
        hasProposal
        onAccept={noop}
        onAlwaysAccept={noop}
        onReject={noop}
        onReview={noop}
        onTestEndToEnd={noop}
        failure={failure}
        onRetry={noop}
      />
    );
    const { rerender } = render(gate(null));
    openMenu("More actions");
    fireEvent.click(screen.getByRole("menuitem", { name: /Test end-to-end/ }));
    expect(screen.queryByRole("button", { name: "Run test" })).not.toBeNull();

    rerender(gate("reload"));
    expect(screen.queryByRole("button", { name: "Run test" })).toBeNull();
    // The row that opened it is locked now, so focus lands on the one live control.
    expect(document.activeElement).toBe(
      screen.getByRole("button", { name: "Try again" }),
    );
    const more = screen.getByRole("button", { name: "More actions" });
    expect(more.hasAttribute("disabled")).toBe(true);
    openMenu("More actions");
    expect(screen.queryByRole("menuitem")).toBeNull();
  });

  it("withholds the every-step claim when the proposal could not be projected", () => {
    render(
      <ReviewGateCard
        latestTurnCause={null}
        turn={turn({ blocks: [completedBlock], review: null })}
        pending
        verdict="untested"
        actionsEnabled
        hasProposal
        onAccept={noop}
        onAlwaysAccept={noop}
        onReject={noop}
        onReview={noop}
        onTestEndToEnd={noop}
      />,
    );

    expect(screen.queryByText(/Each step was tested on its own/)).toBeNull();
    openMenu("More actions");
    expect(
      screen.getByRole("menuitem", { name: /Test end-to-end/ }),
    ).not.toBeNull();
  });

  it("withholds the every-step claim when the proposal still holds an untested step", () => {
    render(
      <ReviewGateCard
        latestTurnCause={null}
        turn={turn({
          blocks: [completedBlock],
          review: {
            blocks: [
              { label: "open_page", blockType: "task", change: "changed" },
              {
                label: "untouched_step",
                blockType: "task",
                change: "unchanged",
                neverTested: true,
              },
            ],
            duplicateWrites: [],
          },
        })}
        pending
        verdict="untested"
        actionsEnabled
        hasProposal
        onAccept={noop}
        onAlwaysAccept={noop}
        onReject={noop}
        onReview={noop}
        onTestEndToEnd={noop}
      />,
    );

    expect(screen.queryByText(/Each step was tested on its own/)).toBeNull();
    openMenu("More actions");
    expect(
      screen.getByRole("menuitem", { name: /Test end-to-end/ }),
    ).not.toBeNull();
  });

  it("states that steps were tested alone, not together, and that the run acts on the site", () => {
    render(
      <ReviewGateCard
        latestTurnCause={null}
        turn={turn({
          proposalDisposition: "review_untested",
          blocks: [completedBlock],
          review: {
            blocks: [
              {
                label: "open_page",
                blockType: "task",
                change: "changed",
                neverTested: false,
              },
            ],
            duplicateWrites: [],
          },
        })}
        pending
        verdict="untested"
        actionsEnabled
        hasProposal
        onAccept={noop}
        onAlwaysAccept={noop}
        onReject={noop}
        onReview={noop}
        onTestEndToEnd={noop}
      />,
    );

    const explainer = screen.getByText(/Each step was tested on its own/);
    expect(explainer.textContent).toContain("not together");
    // The claim offers the test in place, so the overflow menu does not repeat it.
    expect(screen.queryByRole("button", { name: "More actions" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Test end-to-end" }));
    expect(
      screen.getByText(/performs real actions on the site/),
    ).not.toBeNull();
  });
});

describe("ReviewGateCard — block label humanization", () => {
  const noop = () => {};

  it("renders legacy proposals neutrally while keeping the raw label in a title attribute", () => {
    render(
      <ReviewGateCard
        latestTurnCause={null}
        turn={turn({
          draft: {
            blockCount: 1,
            blockLabels: ["extract_titles_v2"],
            summary: null,
          },
          blocks: [
            {
              workflowRunBlockId: "wrb_1",
              label: "old_extract_step",
              blockType: "task",
              state: "drafted",
              lastSeenIteration: 0,
              activity: [],
              startedAt: null,
              endedAt: null,
            },
          ],
        })}
        pending={false}
        verdict={null}
        actionsEnabled={false}
        hasProposal
        onAccept={noop}
        onAlwaysAccept={noop}
        onReject={noop}
        onReview={noop}
      />,
    );

    // Never applied and never decided, so it must not wear the applied check.
    expect(screen.queryByText("✓")).toBeNull();
    expect(screen.queryByText(/Accepted and saved/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { expanded: false }));
    const proposed = screen.getByTitle("extract_titles_v2");
    expect(proposed.textContent).toBe("Extract Titles");
    // A legacy draft has no change classes, so its row announces no change label.
    expect(proposed.parentElement?.textContent).toBe("Extract Titles");
    expect(screen.queryByText("Old Extract Step")).toBeNull();
  });
});

describe("ReviewGateCard — recorded review projection", () => {
  const noop = () => {};

  it("renders all change classes, never-tested markers, and duplicate notes without disabling Accept", () => {
    render(
      <ReviewGateCard
        latestTurnCause={null}
        turn={turn({
          review: {
            blocks: [
              {
                label: "added_export",
                blockType: "google_sheets_write",
                change: "added",
                neverTested: true,
              },
              {
                label: "changed_query",
                blockType: "task",
                change: "changed",
                neverTested: false,
              },
              {
                label: "unchanged_login",
                blockType: "login",
                change: "unchanged",
                neverTested: true,
              },
              {
                label: "removed_cleanup",
                blockType: "task",
                change: "removed",
              },
            ],
            duplicateWrites: [
              {
                blockType: "google_sheets_write",
                blockLabels: ["added_export", "backup_export"],
              },
            ],
          },
        })}
        pending
        verdict="untested"
        actionsEnabled
        hasProposal
        onAccept={noop}
        onAlwaysAccept={noop}
        onReject={noop}
        onReview={noop}
      />,
    );

    // The +/~/− glyphs are decoration; the change class a reader gets is the announced label.
    const announced = (text: string) =>
      screen.queryAllByText(
        (_, el) => el?.textContent?.startsWith(text) ?? false,
      ).length > 0;
    expect(announced("Added: Added Export")).toBe(true);
    expect(announced("Changed: Changed Query")).toBe(true);
    expect(announced("Unchanged: Unchanged Login")).toBe(true);
    expect(announced("Removed: Removed Cleanup")).toBe(true);
    expect(screen.getByTitle("removed_cleanup").className).toContain(
      "line-through",
    );
    expect(screen.getAllByText("Never tested")).toHaveLength(1);
    expect(
      screen.getByText(
        "Added Export and Backup Export write to the same destination.",
      ),
    ).not.toBeNull();
    expect(
      screen.getByRole("button", { name: "Accept" }).hasAttribute("disabled"),
    ).toBe(false);
    openMenu("More accept options");
    expect(
      screen
        .getByRole("menuitem", { name: /Always accept/ })
        .hasAttribute("data-disabled"),
    ).toBe(false);
  });

  it.each([true, false])(
    "lists the blocks whose saved notes and descriptions were kept only with the Doc view on (%s)",
    (docEditorEnabled) => {
      render(
        <ReviewGateCard
          turn={turn({
            blocks: [completedBlock],
            review: {
              blocks: [
                { label: "open_page", blockType: "task", change: "changed" },
                { label: "read_total", blockType: "task", change: "unchanged" },
              ],
              duplicateWrites: [],
              keptNotes: ["open_page", "read_total"],
              keptDescriptions: ["read_total"],
            },
          })}
          pending
          verdict="untested"
          actionsEnabled
          hasProposal
          onAccept={noop}
          onAlwaysAccept={noop}
          onReject={noop}
          onReview={noop}
          docEditorEnabled={docEditorEnabled}
          latestTurnCause={null}
        />,
      );

      expect(
        screen.queryByText("Kept your notes on Open Page and Read Total.") !==
          null,
      ).toBe(docEditorEnabled);
      expect(
        screen.queryByText("Kept your descriptions on Read Total.") !== null,
      ).toBe(docEditorEnabled);
    },
  );

  it("never folds a removed block behind Show more, so a deletion is not accepted unseen", () => {
    render(
      <ReviewGateCard
        latestTurnCause={null}
        turn={turn({
          review: {
            blocks: [
              ...["one", "two", "three", "four", "five"].map((name) => ({
                label: `add_${name}`,
                blockType: "task",
                change: "added" as const,
              })),
              { label: "drop_invite", blockType: "task", change: "removed" },
            ],
            duplicateWrites: [],
          },
        })}
        pending
        verdict="untested"
        actionsEnabled
        hasProposal
        onAccept={noop}
        onAlwaysAccept={noop}
        onReject={noop}
        onReview={noop}
      />,
    );

    expect(screen.queryByTitle("drop_invite")).not.toBeNull();
    expect(screen.queryByTitle("add_five")).toBeNull();
    expect(screen.getByRole("button", { name: "Show 1 more" })).not.toBeNull();
  });

  it("shows an input-only change above the fold of unchanged blocks", () => {
    render(
      <ReviewGateCard
        latestTurnCause={null}
        turn={turn({
          review: {
            blocks: ["one", "two", "three", "four", "five", "six"].map(
              (name) => ({
                label: `keep_${name}`,
                blockType: "task",
                change: "unchanged" as const,
              }),
            ),
            duplicateWrites: [],
            inputs: [{ key: "seed_rows", change: "removed" }],
          },
        })}
        pending
        verdict="untested"
        actionsEnabled
        hasProposal
        onAccept={noop}
        onAlwaysAccept={noop}
        onReject={noop}
        onReview={noop}
      />,
    );

    const input = screen.getByText("seed_rows");
    const fold = screen.getByRole("button", { name: "Show 2 more" });
    expect(
      input.compareDocumentPosition(fold) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(screen.getByText(/· 1 input$/)).toBeTruthy();
  });

  it("counts both blocks and inputs in the header when both change", () => {
    render(
      <ReviewGateCard
        latestTurnCause={null}
        turn={turn({
          review: {
            blocks: [
              { label: "seed_step", blockType: "task", change: "removed" },
            ],
            duplicateWrites: [],
            inputs: [{ key: "seed_rows", change: "removed" }],
          },
        })}
        pending
        verdict="untested"
        actionsEnabled
        hasProposal
        onAccept={noop}
        onAlwaysAccept={noop}
        onReject={noop}
        onReview={noop}
      />,
    );

    expect(screen.getByText(/· 1 block · 1 input$/)).toBeTruthy();
  });

  it("hydrates the optional projection and ignores malformed review payloads", () => {
    const basePayload = {
      turnId: "turn-1",
      turnIndex: 0,
      terminal: "response",
      blocks: [],
    };
    const hydrated = hydrateNarrativeFromPayload({
      ...basePayload,
      review: {
        blocks: [
          {
            label: "saved_step",
            blockType: "task",
            change: "unchanged",
            neverTested: false,
          },
        ],
        duplicateWrites: [],
      },
    });
    const malformed = hydrateNarrativeFromPayload({
      ...basePayload,
      review: { blocks: "not-an-array", duplicateWrites: [] },
    });

    expect(hydrated?.review?.blocks[0]?.label).toBe("saved_step");
    expect(hydrated?.review?.inputs).toEqual([]);
    expect(malformed?.review).toBeNull();
  });

  it("shows input rows from a reloaded payload, dropping a malformed row instead of the review", () => {
    const reloaded = hydrateNarrativeFromPayload({
      turnId: "turn-1",
      turnIndex: 0,
      terminal: "response",
      blocks: [],
      review: {
        blocks: [],
        duplicateWrites: [],
        inputs: [
          { key: "seed_rows", change: "removed" },
          { key: "api_region", change: "added" },
          { key: "row_limit", change: "renamed" },
          "not-a-row",
        ],
      },
    });
    expect(reloaded?.review?.inputs).toEqual([
      { key: "seed_rows", change: "removed" },
      { key: "api_region", change: "added" },
    ]);

    render(
      <ReviewGateCard
        latestTurnCause={null}
        turn={turn({ review: reloaded?.review ?? null })}
        pending
        verdict="untested"
        actionsEnabled
        hasProposal
        onAccept={noop}
        onAlwaysAccept={noop}
        onReject={noop}
        onReview={noop}
      />,
    );

    expect(screen.getByText("seed_rows").parentElement?.className).toContain(
      "line-through",
    );
    expect(
      screen.getByText("api_region").parentElement?.className,
    ).not.toContain("line-through");
    expect(screen.queryByText("row_limit")).toBeNull();
    expect(screen.getByText(/· 2 inputs$/)).toBeTruthy();
  });
});

describe("ReviewGateCard — answered proposals collapse", () => {
  const noop = () => {};

  it("shrinks an accepted proposal to one line whose pill leads with the worst note", () => {
    render(
      <ReviewGateCard
        latestTurnCause={null}
        turn={turn({
          blocks: [failedBlock],
          review: {
            blocks: [
              { label: "add_to_cart", blockType: "task", change: "added" },
              {
                label: "send_receipt",
                blockType: "task",
                change: "added",
                neverTested: true,
              },
              { label: "open_page", blockType: "task", change: "changed" },
            ],
            duplicateWrites: [
              {
                blockType: "task",
                blockLabels: ["add_to_cart", "send_receipt"],
              },
            ],
          },
        })}
        pending={false}
        settled="accepted"
        verdict="untested"
        actionsEnabled
        hasProposal
        onAccept={noop}
        onAlwaysAccept={noop}
        onReject={noop}
        onReview={noop}
      />,
    );

    expect(screen.getByText("Accepted and saved to the workflow")).toBeTruthy();
    // Test failed outranks the warning and the untested block, which the count stands for.
    expect(screen.getByText(/^Test failed/).textContent).toBe(
      "Test failed +2 and 2 more notes",
    );
    expect(screen.queryByTitle("add_to_cart")).toBeNull();
    expect(screen.queryByRole("button", { name: "Accept" })).toBeNull();

    fireEvent.click(screen.getByRole("button", { expanded: false }));
    expect(screen.getByTitle("add_to_cart")).toBeTruthy();
    expect(screen.getByTitle("send_receipt")).toBeTruthy();
    expect(
      screen.getByText(
        "Add To Cart and Send Receipt write to the same destination.",
      ),
    ).toBeTruthy();
  });

  it("leaves unchanged blocks out of the untested count of an accepted proposal", () => {
    render(
      <ReviewGateCard
        latestTurnCause={null}
        turn={turn({
          review: {
            blocks: [
              {
                label: "compute_total",
                blockType: "code",
                change: "changed",
                neverTested: true,
                coverage: "never_run",
              },
              {
                label: "open_portal",
                blockType: "goto_url",
                change: "unchanged",
                neverTested: true,
                coverage: "never_run",
              },
              {
                label: "upload_report",
                blockType: "file_upload",
                change: "unchanged",
                neverTested: true,
                coverage: "never_run",
              },
            ],
            duplicateWrites: [],
          },
        })}
        pending={false}
        settled="accepted"
        verdict="untested"
        actionsEnabled
        hasProposal
        onAccept={noop}
        onAlwaysAccept={noop}
        onReject={noop}
        onReview={noop}
      />,
    );

    expect(screen.getByText("1 untested")).toBeTruthy();
  });

  it("counts inputs beside the named blocks of a collapsed proposal", () => {
    render(
      <ReviewGateCard
        latestTurnCause={null}
        turn={turn({
          review: {
            blocks: [
              { label: "fetch_rows", blockType: "task", change: "changed" },
            ],
            duplicateWrites: [],
            inputs: [
              { key: "seed_rows", change: "removed" },
              { key: "api_region", change: "added" },
            ],
          },
        })}
        pending={false}
        settled="accepted"
        verdict="untested"
        actionsEnabled
        hasProposal
        onAccept={noop}
        onAlwaysAccept={noop}
        onReject={noop}
        onReview={noop}
      />,
    );

    expect(screen.getByText(/Fetch Rows · 2 inputs$/)).toBeTruthy();
  });

  it.each([
    {
      name: "names only the changed block of a two-block accepted proposal",
      second: "changed" as const,
      first: "unchanged" as const,
      header: /Compute Total$/,
    },
    {
      name: "claims no changed blocks when every block of an accepted proposal is unchanged",
      second: "unchanged" as const,
      first: "unchanged" as const,
      header: null,
    },
  ])("$name", ({ first, second, header }) => {
    render(
      <ReviewGateCard
        latestTurnCause={null}
        turn={turn({
          review: {
            blocks: [
              { label: "open_portal", blockType: "goto_url", change: first },
              { label: "compute_total", blockType: "code", change: second },
            ],
            duplicateWrites: [],
          },
        })}
        pending={false}
        settled="accepted"
        verdict="untested"
        actionsEnabled
        hasProposal
        onAccept={noop}
        onAlwaysAccept={noop}
        onReject={noop}
        onReview={noop}
      />,
    );

    expect(screen.queryByText(/Open Portal/)).toBeNull();
    expect(screen.queryByText(/\d+ blocks?$/)).toBeNull();
    if (header) {
      expect(screen.getByText(header)).toBeTruthy();
    } else {
      expect(screen.queryByText(/Compute Total/)).toBeNull();
    }
  });
});

describe("ReviewGateCard — source coverage", () => {
  const noop = () => {};

  it("separates a block run against different source from one never run", () => {
    render(
      <ReviewGateCard
        latestTurnCause={null}
        turn={turn({
          review: {
            blocks: [
              {
                label: "sign_in",
                blockType: "code",
                change: "changed",
                neverTested: true,
                coverage: "different_source",
              },
              {
                label: "read_metric",
                blockType: "code",
                change: "added",
                neverTested: true,
                coverage: "never_run",
              },
              {
                label: "open_portal",
                blockType: "goto_url",
                change: "unchanged",
                neverTested: true,
                coverage: "different_source",
              },
            ],
            duplicateWrites: [],
          },
        })}
        pending
        verdict="untested"
        actionsEnabled
        hasProposal
        onAccept={noop}
        onAlwaysAccept={noop}
        onReject={noop}
        onReview={noop}
      />,
    );

    expect(screen.getAllByText("Different source")).toHaveLength(2);
    expect(screen.getByText("Never tested")).not.toBeNull();
  });

  it("says a renamed block is untested under this name, not that it failed", () => {
    render(
      <ReviewGateCard
        latestTurnCause={null}
        turn={turn({
          review: {
            blocks: [
              {
                label: "sign_in_v2",
                blockType: "code",
                change: "added",
                neverTested: true,
                coverage: "unknown",
              },
              {
                label: "read_metric",
                blockType: "code",
                change: "unchanged",
                neverTested: false,
                coverage: "current_source",
              },
            ],
            duplicateWrites: [],
          },
        })}
        pending
        verdict="untested"
        actionsEnabled
        hasProposal
        onAccept={noop}
        onAlwaysAccept={noop}
        onReject={noop}
        onReview={noop}
      />,
    );

    expect(screen.getByText("Not tested under this name")).not.toBeNull();
    expect(screen.queryByText("Never tested")).toBeNull();
    expect(screen.queryByText(/failed/i)).toBeNull();
    expect(screen.queryByText(/invalid/i)).toBeNull();
  });

  it("stays non-committal on a proposal whose turn published no facts", () => {
    expect(
      getReviewGateVerdict(
        turn({
          proposalDisposition: "auto_applicable",
          turnFacts: {
            factsAvailable: false,
            authoredBlockCount: null,
            matchingSourceBlockCount: null,
            evaluationState: null,
            runId: null,
            runCompleted: null,
            terminalCause: null,
            blocksRunThisTurn: null,
            ranCleanOnCurrentSource: false,
          },
        }),
        null,
      ),
    ).toBe("untested");
  });
});

describe("ReviewGateCard — coverage tags on unchanged blocks", () => {
  const noop = () => {};

  it("tags only added and changed blocks as never tested and leaves unchanged ones out of the fold count", () => {
    const unchanged = ["one", "two", "three", "four", "five"].map((name) => ({
      label: `keep_${name}`,
      blockType: "task",
      change: "unchanged" as const,
      neverTested: true,
      coverage: "never_run" as const,
    }));
    render(
      <ReviewGateCard
        latestTurnCause={null}
        turn={turn({
          review: {
            blocks: [
              {
                label: "compute_total",
                blockType: "code",
                change: "changed",
                neverTested: true,
                coverage: "never_run",
              },
              {
                label: "send_summary",
                blockType: "task",
                change: "added",
                neverTested: true,
                coverage: "never_run",
              },
              ...unchanged,
            ],
            duplicateWrites: [],
          },
        })}
        pending
        verdict="untested"
        actionsEnabled
        hasProposal
        onAccept={noop}
        onAlwaysAccept={noop}
        onReject={noop}
        onReview={noop}
      />,
    );

    expect(screen.getAllByText("Never tested")).toHaveLength(2);
    const fold = screen.getByRole("button", { name: /^Show \d+ more/ });
    expect(fold.textContent).not.toContain("never tested");
    fireEvent.click(fold);
    expect(screen.getAllByText("Never tested")).toHaveLength(2);
  });
});
