// @vitest-environment jsdom

import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { JsonExplorer } from "./JsonExplorer";

const { copyTextMock } = vi.hoisted(() => ({ copyTextMock: vi.fn() }));

vi.mock("@/util/copyText", () => ({ copyText: copyTextMock }));

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("JsonExplorer", () => {
  it("previews nested objects with key/value content instead of object counts", () => {
    render(
      <JsonExplorer
        rootLabel="output"
        value={[
          [
            {
              loop_value: "/runs",
              output_parameter: { name: "run_id" },
              output_value: { id: "wr_1" },
            },
          ],
        ]}
      />,
    );

    expect(screen.queryByText(/Object\(/)).toBeNull();
    expect(screen.getByText(/loop_value: "\/runs"/)).toBeDefined();
    expect(
      screen.getByText(/output_parameter: \{ name: "run_id" \}/),
    ).toBeDefined();
  });

  it("hides compact previews once an expandable section is open", () => {
    render(
      <JsonExplorer
        rootLabel="output"
        value={[
          {
            loop_value: "/runs",
            output_parameter: { name: "run_id" },
          },
        ]}
      />,
    );

    const row = screen.getByRole("button", {
      name: /0.*loop_value.*\/runs/i,
    });
    expect(row.textContent).toContain('loop_value: "/runs"');

    fireEvent.click(row);

    expect(row.textContent).not.toContain('loop_value: "/runs"');
    expect(screen.getByText("loop_value")).toBeDefined();
  });

  it("offers a copy button per node: raw text for leaves, the full subtree for nested nodes", () => {
    render(
      <JsonExplorer
        rootLabel="output"
        value={{ task: { id: "tsk_1" }, status: "completed" }}
      />,
    );

    expect(screen.getAllByRole("button", { name: /^Copy / })).toHaveLength(3);

    fireEvent.click(screen.getByRole("button", { name: "Copy status" }));
    expect(copyTextMock).toHaveBeenLastCalledWith("completed");

    fireEvent.click(screen.getByRole("button", { name: "Copy task" }));
    expect(copyTextMock).toHaveBeenLastCalledWith(
      JSON.stringify({ id: "tsk_1" }, null, 2),
    );
    // Copying a collapsed node must not expand it.
    expect(screen.queryByText("id")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Copy output" }));
    expect(copyTextMock).toHaveBeenLastCalledWith(
      JSON.stringify({ task: { id: "tsk_1" }, status: "completed" }, null, 2),
    );
  });
});
