// @vitest-environment jsdom

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, test, vi } from "vitest";

import { WorkflowScopeContext } from "@/routes/workflows/editor/WorkflowScopeContext";

import { ModelSelector } from "./ModelSelector";

const getMock = vi
  .fn()
  .mockResolvedValue({ data: { models: { "gpt-4o": "GPT-4o" } } });

vi.mock("@/api/AxiosClient", () => ({
  getClient: () => Promise.resolve({ get: getMock }),
}));
vi.mock("@/hooks/useCredentialGetter", () => ({
  useCredentialGetter: () => null,
}));

globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
};
Element.prototype.scrollIntoView ??= () => {};

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function renderSelector(
  readOnly: boolean,
  value: { model_name: string } | null = { model_name: "removed-model-x" },
  onChange: (value: { model_name: string } | null) => void = () => {},
) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <WorkflowScopeContext.Provider value={{ workflowId: "w", readOnly }}>
        <ModelSelector value={value} onChange={onChange} />
      </WorkflowScopeContext.Provider>
    </QueryClientProvider>,
  );
}

function openPicker() {
  fireEvent.click(screen.getByRole("combobox", { name: "Model" }));
}

describe("ModelSelector in a read-only comparison scope", () => {
  test("shows the stored model verbatim and does not fetch /models", () => {
    renderSelector(true);
    expect(screen.getByTestId("model-selector-readonly").textContent).toBe(
      "removed-model-x",
    );
    expect(getMock).not.toHaveBeenCalled();
  });

  test("renders the interactive selector in the live editor scope", () => {
    renderSelector(false);
    expect(screen.queryByTestId("model-selector-readonly")).toBeNull();
  });

  test("marks Claude Opus models as enterprise-only", async () => {
    getMock.mockResolvedValueOnce({
      data: {
        models: {
          "us.anthropic.claude-opus-4-20250514-v1:0": "Anthropic Claude 4 Opus",
          "claude-opus-4-6": "Anthropic Claude 4.6 Opus",
          "claude-opus-4-7": "Anthropic Claude 4.7 Opus",
          "claude-opus-4-8": "Anthropic Claude 4.8 Opus",
          "claude-opus-5": "Anthropic Claude Opus 5",
          "claude-opus-5-5": "Anthropic Claude Opus 5.5",
          "claude-opus-5-6": "Anthropic Claude Opus 5.6",
          "claude-opus-5-6-medium": "Anthropic Claude Opus 5.6 (medium)",
          "claude-opus-5-6-high": "Anthropic Claude Opus 5.6 (high)",
        },
      },
    });

    renderSelector(false, null);
    openPicker();

    expect(await screen.findByText("Anthropic Claude 4 Opus")).toBeTruthy();
    expect(
      screen.queryByText("Anthropic Claude 4.6 Opus (deprecated)"),
    ).toBeNull();
    expect(await screen.findByText("Anthropic Claude 4.7 Opus")).toBeTruthy();
    expect(await screen.findByText("Anthropic Claude 4.8 Opus")).toBeTruthy();
    expect(
      screen.queryByText("Anthropic Claude Opus 5 (deprecated)"),
    ).toBeNull();
    expect(await screen.findByText("Anthropic Claude Opus 5.5")).toBeTruthy();
    expect(screen.getAllByText("Enterprise")).toHaveLength(7);
  });

  test("marks selected deprecated Claude Opus 4.5 as enterprise-only", async () => {
    getMock.mockResolvedValueOnce({
      data: {
        models: {
          "claude-opus-4-5-20251101": "Anthropic Claude 4.5 Opus",
        },
      },
    });

    renderSelector(false, { model_name: "claude-opus-4-5-20251101" });
    openPicker();

    expect(
      await screen.findByRole("option", {
        name: /^Anthropic Claude 4\.5 Opus \(deprecated\)\s*Enterprise$/,
      }),
    ).toBeTruthy();
  });

  test("hides newly deprecated models unless currently selected", async () => {
    getMock.mockResolvedValueOnce({
      data: {
        models: {
          "azure/gpt-5.2": "GPT 5.2",
          "claude-opus-4-5-20251101": "Anthropic Claude 4.5 Opus",
          "mercury-2": "Inception Mercury 2",
          "azure/gpt-6-sol": "GPT 6 Sol",
          "azure/gpt-6.2-sol": "GPT 6.2 Sol",
        },
      },
    });

    renderSelector(false, null);
    openPicker();

    expect(await screen.findByText("GPT 6.2 Sol")).toBeTruthy();
    expect(screen.queryByText("GPT 6 Sol (deprecated)")).toBeNull();
    expect(screen.queryByText("GPT 5.2 (deprecated)")).toBeNull();
    expect(
      screen.queryByText("Anthropic Claude 4.5 Opus (deprecated)"),
    ).toBeNull();
    expect(screen.queryByText("Inception Mercury 2 (deprecated)")).toBeNull();
  });

  test("keeps a selected deprecated model visible", async () => {
    getMock.mockResolvedValueOnce({
      data: {
        models: {
          "azure/gpt-5.2": "GPT 5.2",
          "azure/gpt-5.4": "GPT 5.4",
        },
      },
    });

    renderSelector(false, { model_name: "azure/gpt-5.2" });
    openPicker();

    expect(
      await screen.findByRole("option", { name: "GPT 5.2 (deprecated)" }),
    ).toBeTruthy();
  });

  test("finds a model by typing part of its name and saves its id", async () => {
    /** Catches the picker saving the shown name, or nothing, instead of the model id. */
    getMock.mockResolvedValueOnce({
      data: {
        models: {
          "azure/gpt-6.2-sol": "GPT 6.2 Sol",
          "claude-sonnet-5-6": "Anthropic Claude Sonnet 5.6",
        },
      },
    });
    const saved: Array<{ model_name: string } | null> = [];

    renderSelector(false, null, (model) => saved.push(model));
    openPicker();
    await screen.findByText("GPT 6.2 Sol");
    fireEvent.change(screen.getByPlaceholderText("Search models"), {
      target: { value: "sonnet5.6" },
    });

    expect(screen.queryByText("GPT 6.2 Sol")).toBeNull();
    fireEvent.click(screen.getByText("Anthropic Claude Sonnet 5.6"));
    expect(saved).toEqual([{ model_name: "claude-sonnet-5-6" }]);
  });

  test("surfaces Gemini 3.5 Flash Lite and hides the replaced Gemini 3.6 Flash", async () => {
    getMock.mockResolvedValueOnce({
      data: {
        models: {
          "gemini-3.5-flash-lite": "Gemini 3.5 Flash Lite",
          "gemini-3.6-flash": "Gemini 3.6 Flash",
        },
      },
    });

    renderSelector(false, null);
    openPicker();

    expect(await screen.findByText("Gemini 3.5 Flash Lite")).toBeTruthy();
    expect(screen.queryByText("Gemini 3.6 Flash (deprecated)")).toBeNull();
  });
});
