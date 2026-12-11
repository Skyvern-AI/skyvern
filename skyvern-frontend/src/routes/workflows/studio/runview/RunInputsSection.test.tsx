// @vitest-environment jsdom

import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, test, vi } from "vitest";

import type { WorkflowParameter } from "../../types/workflowTypes";
import { runDataHeadingClassName } from "./RunDataTable";
import { RunInputsSection } from "./RunInputsSection";

vi.mock("../../hooks/useCredentialQuery", () => ({
  useCredentialQuery: (id: string) => ({
    data:
      id === "cred_known"
        ? { credential_id: id, name: "Portal login", vault_type: "onepassword" }
        : undefined,
  }),
}));

const emptyProps = {
  parameters: [],
  meta: [],
};

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("RunInputsSection", () => {
  test("groups parameters, credentials, and run settings", () => {
    render(
      <RunInputsSection
        {...emptyProps}
        parameters={[
          ["synthetic_key", "synthetic value"],
          [
            "login",
            "cred_known",
            {
              workflow_parameter_type: "credential_id",
            } as unknown as WorkflowParameter,
          ],
          [
            "backup_login",
            "cred_unknown",
            {
              workflow_parameter_type: "credential_id",
            } as unknown as WorkflowParameter,
          ],
        ]}
        meta={[{ label: "Browser", value: "chrome" }]}
      />,
    );

    const headingElements = screen.getAllByRole("heading");
    const headings = headingElements.map((h) => h.textContent);
    expect(headings).toEqual(["Parameters", "Credentials", "Run settings"]);
    // Inputs headers share the Outputs view's header style.
    for (const heading of headingElements) {
      expect(heading.className).toBe(runDataHeadingClassName);
    }
    expect(screen.getByText("synthetic value")).not.toBeNull();
    // A credential reads by name and source, not its id.
    expect(screen.getByText("Portal login")).not.toBeNull();
    expect(screen.getByText("· 1Password")).not.toBeNull();
    expect(screen.queryByText("cred_known")).toBeNull();
    // An unresolved credential falls back to its id.
    expect(screen.getByText("cred_unknown")).not.toBeNull();
  });

  test('hides empty rows, drops all-empty sections, and keeps 0, false and "0"', () => {
    render(
      <RunInputsSection
        {...emptyProps}
        parameters={[
          ["count", 0],
          ["enabled", false],
          ["code", "0"],
          ["blank", "   "],
          ["missing", null],
          ["list", []],
          ["bag", {}],
        ]}
        meta={[
          { label: "Started by", value: "" },
          { label: "Webhook", value: "  " },
        ]}
      />,
    );

    expect(screen.getAllByRole("heading").map((h) => h.textContent)).toEqual([
      "Parameters",
    ]);
    for (const key of ["count", "enabled", "code"]) {
      expect(screen.getByText(key)).not.toBeNull();
    }
    expect(screen.getAllByText("0")).toHaveLength(2);
    expect(screen.getByText("false")).not.toBeNull();
    for (const key of ["blank", "missing", "list", "bag", "Started by"]) {
      expect(screen.queryByText(key)).toBeNull();
    }
    expect(screen.queryByText("—")).toBeNull();
  });

  test("shows an empty state when every input is empty", () => {
    render(
      <RunInputsSection
        {...emptyProps}
        parameters={[["blank", ""]]}
        meta={[{ label: "Webhook", value: "" }]}
      />,
    );
    expect(screen.queryByRole("heading")).toBeNull();
    expect(screen.getByText("No inputs for this run")).not.toBeNull();
  });

  test("renders a nested parameter value as a collapsed, expandable row", () => {
    render(
      <RunInputsSection
        {...emptyProps}
        parameters={[
          ["invoice_url", "https://example.test/invoice.pdf"],
          ["line_items", { count: 3 }],
        ]}
      />,
    );

    expect(
      screen.queryByText("https://example.test/invoice.pdf"),
    ).not.toBeNull();
    expect(screen.queryByText("count")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Expand line_items" }));
    expect(screen.getByText("count")).not.toBeNull();
    expect(
      screen.getAllByRole("button", { name: "Copy to clipboard" }),
    ).toHaveLength(3);
  });

  test("the JSON view shows the raw run inputs", () => {
    render(
      <RunInputsSection
        {...emptyProps}
        parameters={[["synthetic_key", "synthetic value"]]}
        rawInputs={{ synthetic_key: "synthetic value" }}
      />,
    );
    fireEvent.mouseDown(screen.getByRole("tab", { name: "JSON" }), {
      button: 0,
      ctrlKey: false,
    });
    expect(screen.queryByRole("heading", { name: "Parameters" })).toBeNull();
    expect(screen.getByRole("group", { name: "JSON actions" })).not.toBeNull();
  });

  test("renders run settings as copyable label/value pairs, including TOTP", () => {
    render(
      <RunInputsSection
        {...emptyProps}
        meta={[
          { label: "TOTP URL", value: "https://example.test/totp" },
          { label: "TOTP identifier", value: "totp-identifier-1" },
        ]}
      />,
    );

    expect(screen.queryByText("Run settings")).not.toBeNull();
    expect(screen.queryByText("Parameters")).toBeNull();
    expect(screen.queryByText("TOTP URL")).not.toBeNull();
    expect(screen.queryByText("https://example.test/totp")).not.toBeNull();
    expect(screen.queryByText("TOTP identifier")).not.toBeNull();
    expect(screen.queryByText("totp-identifier-1")).not.toBeNull();
    expect(
      screen.getAllByRole("button", { name: "Copy to clipboard" }),
    ).toHaveLength(2);
  });
});
