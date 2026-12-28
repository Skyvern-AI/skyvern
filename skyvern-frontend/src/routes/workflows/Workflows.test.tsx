// @vitest-environment jsdom

import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { Workflows } from "./Workflows";

vi.mock("./WorkflowsFlat", () => ({
  WorkflowsFlat: () => <div data-testid="workflows-flat" />,
}));

describe("Workflows", () => {
  afterEach(() => {
    cleanup();
  });

  it("renders the flat folders/list", () => {
    render(<Workflows />);

    expect(screen.getByTestId("workflows-flat")).toBeTruthy();
  });
});
