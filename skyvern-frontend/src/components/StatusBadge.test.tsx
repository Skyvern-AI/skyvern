// @vitest-environment jsdom

import { render, screen } from "@testing-library/react";
import { describe, expect, test } from "vitest";

import { Status } from "@/api/types";

import { StatusBadge } from "./StatusBadge";

// No TooltipProvider wrapper on purpose: the collapsible badge self-provides one,
// so it must render without an ancestor provider (Radix Tooltip throws otherwise).
function renderCollapsible(status: Status | "pending") {
  return render(<StatusBadge status={status} collapsible />);
}

// Equal-width chips also hold every other label, invisibly, in the same grid cell.
function shownLabel(text: string) {
  const shown = screen
    .getAllByText(text)
    .filter((element) => element.getAttribute("aria-hidden") === null);
  expect(shown).toHaveLength(1);
  return shown[0]!;
}

describe("StatusBadge", () => {
  test("always renders the status text, visually hidden below md", () => {
    render(<StatusBadge status={Status.Completed} />);

    const label = shownLabel("Completed").parentElement!;
    expect(label.classList.contains("sr-only")).toBe(true);
    expect(label.classList.contains("md:not-sr-only")).toBe(true);
  });

  test("keeps the label visible at every width when alwaysShowLabel is set", () => {
    render(<StatusBadge status={Status.Terminated} alwaysShowLabel />);

    const label = shownLabel("Terminated").parentElement!;
    expect(label.classList.contains("sr-only")).toBe(false);
    expect(label.classList.contains("md:not-sr-only")).toBe(false);
  });

  test("exposes the status text as a tooltip", () => {
    render(<StatusBadge status={Status.Running} />);

    expect(screen.getByTitle("Running")).not.toBeNull();
  });

  test("humanizes timed_out with only the first letter capitalized", () => {
    render(<StatusBadge status={Status.TimedOut} />);

    expect(shownLabel("Timed out")).not.toBeNull();
    expect(screen.getByTitle("Timed out")).not.toBeNull();
  });
});

describe("StatusBadge collapsible", () => {
  test("hides the label until the container is wide (@container, not viewport)", () => {
    renderCollapsible(Status.Completed);

    const label = screen.getByText("Completed");
    expect(label.classList.contains("sr-only")).toBe(true);
    expect(
      label.classList.contains(
        "[@container_status_(min-width:384px)]:not-sr-only",
      ),
    ).toBe(true);
    expect(label.classList.contains("md:not-sr-only")).toBe(false);
  });

  test("hugs its label when expanded instead of the table column width", () => {
    const { container } = renderCollapsible(Status.Completed);

    const badge = container.querySelector('[aria-label="Completed"]');
    expect(badge?.querySelector(".invisible[aria-hidden]")).toBeNull();
    expect(
      badge?.classList.contains("[@container_status_(min-width:384px)]:px-2.5"),
    ).toBe(true);
    expect(
      badge?.classList.contains(
        "[@container_status_(min-width:384px)]:justify-start",
      ),
    ).toBe(false);
  });

  test("keeps the full status as the accessible name when icon-only", () => {
    renderCollapsible(Status.Running);

    const badge = screen.getByLabelText("Running");
    // role=img guarantees AT announces the aria-label for the icon-only pill
    expect(badge.getAttribute("role")).toBe("img");
  });

  test("with alwaysShowLabel the label stays visible (no sr-only collapse)", () => {
    render(
      <StatusBadge status={Status.Completed} collapsible alwaysShowLabel />,
    );

    const label = screen.getByText("Completed");
    expect(label.classList.contains("sr-only")).toBe(false);
    expect(
      label.classList.contains(
        "[@container_status_(min-width:384px)]:not-sr-only",
      ),
    ).toBe(false);
  });

  test("wraps the badge in a keyboard-focusable tooltip trigger", () => {
    const { container } = renderCollapsible(Status.Completed);

    const trigger = container.querySelector("span.inline-flex.shrink-0");
    expect(trigger).not.toBeNull();
    expect(trigger?.getAttribute("tabindex")).toBe("0");
    expect(trigger?.querySelector('[aria-label="Completed"]')).not.toBeNull();
  });

  test("drops the native title in favor of the tooltip", () => {
    renderCollapsible(Status.Completed);

    expect(screen.queryByTitle("Completed")).toBeNull();
  });
});

describe("StatusBadge when not collapsible", () => {
  test("keeps viewport breakpoints, native title, and no tooltip wrapper", () => {
    const { container } = render(<StatusBadge status={Status.Completed} />);

    const badge = container.firstElementChild;
    expect(badge?.getAttribute("aria-label")).toBeNull();
    expect(badge?.getAttribute("role")).toBeNull();
    expect(badge?.classList.contains("md:px-2.5")).toBe(true);
    expect(screen.getByTitle("Completed")).not.toBeNull();
    expect(container.querySelector("span.inline-flex.shrink-0")).toBeNull();
  });
});
