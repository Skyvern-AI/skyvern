// @vitest-environment jsdom

import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, test, vi } from "vitest";

import {
  Status,
  type WorkflowRunStatusApiResponseWithWorkflow,
} from "@/api/types";
import { TooltipProvider } from "@/components/ui/tooltip";
import { compactLocalDateTime } from "@/util/timeFormat";
import { FeatureFlagContext } from "@/hooks/useFeatureFlag";

import { RunSummaryStrip } from "./RunSummaryStrip";

const savedProfile = vi.hoisted(() => ({
  lookup: "found" as "found" | "refetching" | "refetching_again" | "failed",
}));
// A deleted profile's earlier lookup stays cached, and successful, until the
// refetch on this visit fails.
vi.mock("@/routes/browserProfiles/hooks/useBrowserProfileQuery", () => ({
  useBrowserProfileQuery: (profileId: string | undefined) => ({
    data: profileId ? { browser_profile_id: profileId } : undefined,
    isSuccess: Boolean(profileId) && savedProfile.lookup !== "failed",
    isFetchedAfterMount:
      Boolean(profileId) && savedProfile.lookup !== "refetching",
    isFetching: savedProfile.lookup.startsWith("refetching"),
  }),
}));

afterEach(cleanup);

function makeRun(
  overrides: Partial<WorkflowRunStatusApiResponseWithWorkflow> = {},
): WorkflowRunStatusApiResponseWithWorkflow {
  return {
    workflow_run_id: "wr_123",
    status: Status.Completed,
    created_at: "2026-06-30T23:59:00Z",
    queued_at: "2026-06-30T23:59:30Z",
    started_at: "2026-07-01T00:00:00Z",
    finished_at: "2026-07-01T00:05:00Z",
    failure_category: null,
    ...overrides,
  } as WorkflowRunStatusApiResponseWithWorkflow;
}

function renderStrip(
  run: WorkflowRunStatusApiResponseWithWorkflow,
  liveElapsed: string | null = null,
) {
  return render(
    // The studio shell provides this in production (StudioShell root).
    <MemoryRouter>
      <TooltipProvider delayDuration={0}>
        <RunSummaryStrip
          workflowRun={run}
          timeline={undefined}
          liveElapsed={liveElapsed}
        />
      </TooltipProvider>
    </MemoryRouter>,
  );
}

const durationChip = (text: string) =>
  screen.getByText(
    (_, node) =>
      node?.getAttribute("tabindex") === "0" && node.textContent === text,
  );

describe("RunSummaryStrip duration", () => {
  test("shows a single elapsed chip for a finalized run", () => {
    renderStrip(makeRun());
    expect(durationChip("5m 0s")).toBeTruthy();
    expect(
      screen.getByText(compactLocalDateTime("2026-06-30T23:59:00Z")),
    ).toBeTruthy();
    expect(screen.queryByText(/Created/)).toBeNull();
    expect(screen.queryByText(/Ran for/)).toBeNull();
    expect(screen.queryByText(/^Started /)).toBeNull();
    expect(screen.queryByText(/^Finished /)).toBeNull();
  });

  test("the duration tooltip adds queue/start/finish without repeating Created", async () => {
    renderStrip(makeRun());
    fireEvent.focus(durationChip("5m 0s"));
    const tooltip = await screen.findByRole("tooltip");
    const breakdown = within(tooltip);
    expect(breakdown.queryByText(/Created /)).toBeNull();
    expect(breakdown.getByText(/Queued /)).toBeTruthy();
    expect(breakdown.getByText(/Started /)).toBeTruthy();
    expect(breakdown.getByText(/Finished /)).toBeTruthy();
  });

  test("shows started without an elapsed chip while the run is not finalized", () => {
    renderStrip(makeRun({ status: Status.Running }));
    expect(screen.getByText(/^Started /)).toBeTruthy();
    expect(screen.queryByText(/^Ran for /)).toBeNull();
  });

  test("a live run shows the ticking elapsed in the chip's place instead of the start date", () => {
    renderStrip(makeRun({ status: Status.Running }), "2m 14s");
    expect(durationChip("2m 14s")).toBeTruthy();
    expect(screen.queryByText(/^Started /)).toBeNull();
    expect(screen.queryByText(/^Ran for /)).toBeNull();
  });

  test("credits join the meta line only when the run used some", () => {
    renderStrip(makeRun({ credits_used: 3, cached_credits_used: 2 }));
    expect(screen.getByText("5 credits")).toBeTruthy();
    cleanup();
    renderStrip(makeRun({ credits_used: 0, cached_credits_used: 0 }));
    expect(screen.queryByText(/credits/)).toBeNull();
  });

  test("a finalized run that never started falls back to the raw chips", () => {
    renderStrip(makeRun({ status: Status.Failed, started_at: null }));
    expect(screen.getByText(/^Finished /)).toBeTruthy();
    expect(screen.queryByText(/^Ran for /)).toBeNull();
  });

  test("renders no dates when the run has not started", () => {
    renderStrip(makeRun({ status: Status.Running, started_at: null }));
    expect(screen.queryByText(/^Started /)).toBeNull();
    expect(screen.queryByText(/^Ran for /)).toBeNull();
  });
});

describe("RunSummaryStrip status badge", () => {
  test("adopts the collapsible badge inside its own container", () => {
    const { container } = renderStrip(makeRun({ status: Status.Completed }));

    expect(
      container.querySelector('[class*="container-name:status"]'),
    ).not.toBeNull();
    // aria-label is only present in the badge's collapsible mode
    expect(container.querySelector('[aria-label="completed"]')).not.toBeNull();
  });

  test("renders no links — ids live in the top bar and the Inputs view", () => {
    renderStrip(makeRun());
    expect(screen.queryByRole("link")).toBeNull();
    cleanup();
    const run = makeRun({
      started_by: { title: "Gmail: New email", detail: "Example subject" },
    });
    const view = render(
      <MemoryRouter>
        <TooltipProvider>
          <FeatureFlagContext.Provider value={() => false}>
            <RunSummaryStrip workflowRun={run} liveElapsed={null} />
          </FeatureFlagContext.Provider>
        </TooltipProvider>
      </MemoryRouter>,
    );
    expect(screen.queryByText("Gmail: New email")).toBeNull();
    view.rerender(
      <MemoryRouter>
        <TooltipProvider>
          <FeatureFlagContext.Provider value={() => true}>
            <RunSummaryStrip workflowRun={run} liveElapsed={null} />
          </FeatureFlagContext.Provider>
        </TooltipProvider>
      </MemoryRouter>,
    );
    expect(screen.getByText("Gmail: New email")).toBeTruthy();
    expect(screen.getByText(/Example subject/)).toBeTruthy();
    view.rerender(
      <MemoryRouter>
        <TooltipProvider>
          <FeatureFlagContext.Provider value={() => true}>
            <RunSummaryStrip
              workflowRun={{
                ...run,
                started_by: { title: "Gmail: New email", detail: null },
              }}
              liveElapsed={null}
            />
          </FeatureFlagContext.Provider>
        </TooltipProvider>
      </MemoryRouter>,
    );
    expect(screen.getByText("Gmail: New email")).toBeTruthy();
    expect(screen.queryByText(/Example subject/)).toBeNull();
  });
});

describe("RunSummaryStrip failure category", () => {
  test("the failure category is left to the failure line", () => {
    renderStrip(
      makeRun({
        status: Status.Failed,
        failure_category: [
          {
            category: "WEBSITE_ERROR",
            confidence_float: 1,
            reasoning: "The site returned 502 Bad Gateway.",
          },
        ],
      }),
    );
    expect(screen.queryByText("Website error")).toBeNull();
  });

  test("a run tagged with a signed-out saved profile links to that profile's Refresh dialog", () => {
    const signInFailure = (reason_code: string) =>
      makeRun({
        status: Status.Failed,
        browser_profile_id: "bp_1",
        failure_category: [
          {
            category: "AUTH_FAILURE",
            confidence_float: 0.9,
            reasoning: "stopped at a sign-in",
            reason_code,
          },
        ],
      });

    savedProfile.lookup = "found";
    renderStrip(signInFailure("saved_profile_signed_out"));
    expect(
      screen
        .getByRole("link", { name: "Sign in again to refresh" })
        .getAttribute("href"),
    ).toBe("/browser-profiles/bp_1?refresh=1");

    cleanup();
    renderStrip(signInFailure("sign_in_form_visible"));
    expect(screen.queryByRole("link")).toBeNull();

    cleanup();
    const malformed = signInFailure("saved_profile_signed_out");
    renderStrip({
      ...malformed,
      failure_category: [
        null,
        ...(malformed.failure_category ?? []),
      ] as unknown as typeof malformed.failure_category,
    });
    expect(
      screen.getByRole("link", { name: "Sign in again to refresh" }),
    ).toBeTruthy();

    for (const lookup of [
      "refetching",
      "refetching_again",
      "failed",
    ] as const) {
      cleanup();
      savedProfile.lookup = lookup;
      renderStrip(signInFailure("saved_profile_signed_out"));
      expect(screen.queryByRole("link")).toBeNull();
    }
  });

  test("a saved run whose pinned browser session ended before its lease links to browser sessions", () => {
    const leaseFailure = (reason_code: string) =>
      makeRun({
        status: Status.Failed,
        failure_category: [
          {
            category:
              reason_code === "browser_session_expired_before_run"
                ? "BROWSER_SESSION_EXPIRED"
                : "BROWSER_ERROR",
            confidence_float: 1.0,
            reasoning: "the session had already closed",
            reason_code,
          },
        ],
      });

    renderStrip(leaseFailure("browser_session_expired_before_run"));
    expect(
      screen
        .getByRole("link", { name: "Review browser sessions" })
        .getAttribute("href"),
    ).toBe("/browser-sessions");

    for (const reasonCode of [
      "browser_session_closed",
      "browser_session_startup_timeout",
    ]) {
      cleanup();
      renderStrip(leaseFailure(reasonCode));
      expect(
        screen
          .getByRole("link", { name: "Review browser sessions" })
          .getAttribute("href"),
      ).toBe("/browser-sessions");
    }

    cleanup();
    renderStrip(leaseFailure("unrelated_failure"));
    expect(screen.queryByRole("link")).toBeNull();
  });
});
