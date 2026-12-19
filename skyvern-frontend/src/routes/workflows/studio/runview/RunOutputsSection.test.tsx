// @vitest-environment jsdom

import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, test, vi } from "vitest";

vi.mock("./OverviewCodeBlock", () => ({
  OverviewCodeBlock: ({ value }: { value: string }) => <pre>{value}</pre>,
}));

import { runDataHeadingClassName } from "./RunDataTable";
import { RunOutputsSection } from "./RunOutputsSection";

function expectSharedHeadingStyle() {
  const headings = screen.getAllByRole("heading");
  expect(headings.length).toBeGreaterThan(0);
  for (const heading of headings) {
    expect(heading.className).toBe(runDataHeadingClassName);
    expect(heading.querySelector(".font-mono")).toBeNull();
  }
}

const baseProps = {
  outputs: null,
  extractedInformation: null,
  files: [],
  errors: [],
};

afterEach(cleanup);

describe("RunOutputsSection run outputs", () => {
  const outputs = {
    extracted_information: { answer: 42 },
    additional_output: "full-run-only",
  };

  test("renders files, then extracted information, then per-block outputs", () => {
    render(
      <RunOutputsSection
        {...baseProps}
        outputs={outputs}
        extractedInformation={{ answer: 42 }}
        files={[{ url: "https://x.test/y.pdf", filename: "y.pdf", size: 2048 }]}
      />,
    );
    expect(screen.getAllByRole("heading").map((h) => h.textContent)).toEqual([
      "Files · 1",
      "Extracted information",
      "additional",
    ]);
    expect(screen.getByText("2.0 KB")).not.toBeNull();
    // Outputs carry no summarize action.
    expect(screen.queryByRole("button", { name: /summar/i })).toBeNull();
    // The full outputs object carries a field that is absent from extracted info.
    expect(screen.getByText(/full-run-only/)).not.toBeNull();
  });

  test("renders no run outputs section when outputs is null", () => {
    render(
      <RunOutputsSection
        {...baseProps}
        files={[{ url: "https://x.test/y.pdf", filename: "y.pdf" }]}
      />,
    );
    expect(screen.queryByText("Run outputs")).toBeNull();
  });

  test("hides the run outputs header when outputs holds only extracted_information", () => {
    render(
      <RunOutputsSection
        {...baseProps}
        outputs={{ extracted_information: { answer: 42 } }}
        extractedInformation={{ answer: 42 }}
      />,
    );
    // Extracted information keeps its own dedicated section.
    expect(screen.queryByText("Extracted information")).not.toBeNull();
    // No per-field run outputs remain, so no empty per-block section.
    expect(screen.queryByText("Run outputs")).toBeNull();
  });

  test("titles each block's outputs with its label and block type, one row per key", () => {
    render(
      <RunOutputsSection
        {...baseProps}
        outputs={{
          extracted_information: { answer: 42 },
          open_site_output: {
            task_id: "tsk_1",
            status: "completed",
            extracted_information: "Home",
          },
          get_stars_output: 22600,
        }}
        extractedInformation={{ answer: 42 }}
        blockTypes={new Map([["open_site", "navigation"]])}
      />,
    );

    const headings = screen.getAllByRole("heading").map((h) => h.textContent);
    expect(headings).toContain("open_site · Browser Task");
    // A block missing from the definition keeps its bare label.
    expect(headings).toContain("get_stars");
    expect(headings).not.toContain("extracted_information");
    expectSharedHeadingStyle();
    expect(screen.getByText("· Browser Task").className).toContain(
      "text-muted-foreground",
    );
    expect(screen.getByText("extracted_information")).not.toBeNull();
    expect(screen.getByText("Home")).not.toBeNull();
    expect(screen.queryByText("task_id")).toBeNull();
    expect(screen.getByText("22600")).not.toBeNull();
  });

  test('hides empty output rows and all-empty blocks; keeps 0, false and "0"', () => {
    render(
      <RunOutputsSection
        {...baseProps}
        outputs={{
          filled_output: {
            total: 0,
            ok: false,
            code: "0",
            note: " ",
            items: [],
            meta: {},
            gone: null,
          },
          empty_output: { a: null, b: [] },
          null_output: null,
          extracted_information: null,
        }}
        extractedInformation={null}
      />,
    );

    expect(screen.getAllByRole("heading").map((h) => h.textContent)).toEqual([
      "filled",
    ]);
    for (const key of ["total", "ok", "code"]) {
      expect(screen.getByText(key)).not.toBeNull();
    }
    for (const key of ["note", "items", "meta", "gone"]) {
      expect(screen.queryByText(key)).toBeNull();
    }
    expect(screen.queryByText("—")).toBeNull();
  });

  test("prunes each block by its type and nests long values behind a collapsed row", () => {
    render(
      <RunOutputsSection
        {...baseProps}
        outputs={{
          fetch_output: {
            status_code: 200,
            response_body: { items: [{ id: 1 }, { id: 2 }] },
            response_headers: { "content-type": "application/json" },
            request_url: "https://api.example.test",
          },
        }}
        blockTypes={new Map([["fetch", "http_request"]])}
      />,
    );

    expect(screen.getByText("status_code")).not.toBeNull();
    expect(screen.queryByText("response_headers")).toBeNull();
    expect(screen.queryByText("request_url")).toBeNull();
    // Nested values start collapsed.
    expect(screen.queryByText("items")).toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: "Expand response_body" }),
    );
    expect(screen.getByText("items")).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Expand items" }));
    expect(screen.getByText("[1]")).not.toBeNull();
  });

  test("the JSON view keeps empty fields", () => {
    render(
      <RunOutputsSection {...baseProps} outputs={{ a_output: { b: null } }} />,
    );
    fireEvent.mouseDown(screen.getByRole("tab", { name: "JSON" }), {
      button: 0,
      ctrlKey: false,
    });
    expect(screen.getByText(/"b": null/)).not.toBeNull();
  });

  test("the JSON view shows the raw outputs", () => {
    render(
      <RunOutputsSection {...baseProps} outputs={{ a_output: { b: 1 } }} />,
    );
    fireEvent.mouseDown(screen.getByRole("tab", { name: "JSON" }), {
      button: 0,
      ctrlKey: false,
    });
    expect(screen.queryByRole("heading")).toBeNull();
    expect(screen.getByText(/"b": 1/)).not.toBeNull();
  });
});

describe("RunOutputsSection headers", () => {
  test("files, extracted information, errors and webhook headers share the inputs header style", () => {
    render(
      <RunOutputsSection
        {...baseProps}
        extractedInformation={{ answer: 42 }}
        files={[{ url: "https://x.test/y.pdf", filename: "y.pdf" }]}
        errors={[{ error_code: "E_SYNTH", reasoning: "synthetic failure" }]}
        webhookFailureReason="Webhook endpoint returned 500"
      />,
    );
    const headings = screen.getAllByRole("heading").map((h) => h.textContent);
    expect(headings).toEqual(
      expect.arrayContaining([
        "Errors · 1",
        "Webhook failure reason",
        "Files · 1",
        "Extracted information",
      ]),
    );
    expectSharedHeadingStyle();
  });

  test("loop iteration and inner block headers share the header style", () => {
    render(
      <RunOutputsSection
        {...baseProps}
        outputs={{
          each_row_output: [
            [
              {
                loop_value: "first-value",
                output_parameter: { key: "check_output" },
                output_value: { branch_taken: "yes", evaluations: [] },
              },
            ],
          ],
        }}
        blockTypes={
          new Map([
            ["each_row", "for_loop"],
            ["check", "conditional"],
          ])
        }
      />,
    );
    const headings = screen.getAllByRole("heading").map((h) => h.textContent);
    expect(headings).toEqual(
      expect.arrayContaining(["Iteration 1 · first-value", "check"]),
    );
    expectSharedHeadingStyle();
  });
});

describe("RunOutputsSection task 2.0 and webhook surfaces", () => {
  test("renders the webhook failure reason", () => {
    render(
      <RunOutputsSection
        {...baseProps}
        webhookFailureReason="Webhook endpoint returned 500"
      />,
    );
    expect(screen.queryByText("Webhook failure reason")).not.toBeNull();
    expect(screen.queryByText("Webhook endpoint returned 500")).not.toBeNull();
  });

  test("renders the task 2.0 output", () => {
    render(
      <RunOutputsSection {...baseProps} observerOutput={{ answer: 42 }} />,
    );
    expect(screen.queryByText("Task 2.0 output")).not.toBeNull();
    expect(screen.getByText("42")).not.toBeNull();
  });

  test("renders nothing without any output signal", () => {
    const { container } = render(<RunOutputsSection {...baseProps} />);
    expect(container.firstChild).toBeNull();
  });
});
