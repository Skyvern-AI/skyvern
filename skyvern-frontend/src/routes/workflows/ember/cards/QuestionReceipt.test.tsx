// @vitest-environment jsdom
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import type { QuestionInteraction } from "../emberTypes";
import { QuestionReceipt } from "./QuestionReceipt";

afterEach(cleanup);

const asked: QuestionInteraction = {
  interaction_id: "interaction",
  turn_id: "turn",
  tool_call_id: "call",
  status: "pending",
  response: null,
  created_at: "2026-09-04T00:00:00Z",
  resolved_at: null,
  parts: [
    {
      part_id: "first",
      prompt: "Which format?",
      choices: [{ choice_id: "pdf", text: "PDF" }],
    },
    {
      part_id: "second",
      prompt: "Which format?",
      choices: [{ choice_id: "csv", text: "CSV" }],
    },
  ],
};

it("marks where a pending question was asked without repeating the tray's call to action", () => {
  render(<QuestionReceipt interaction={asked} />);
  expect(screen.getByText("Ember asked 2 questions")).toBeTruthy();
  expect(screen.queryByText(/answer below/)).toBeNull();
  expect(screen.queryByRole("button")).toBeNull();
  expect(screen.queryByText("Which format?")).toBeNull();
});

it("hydrates the record from persisted IDs after remounting, settled inline as a summary that opens to the picks and the sign-in's detail", () => {
  const resolved: QuestionInteraction = {
    ...asked,
    parts: [
      ...asked.parts,
      { part_id: "third", prompt: "Anything else?", choices: [] },
    ],
    status: "resolved",
    response: {
      answers: [{ part_id: "second", choice_id: "csv", text: "Zip it" }],
    },
  };
  const first = render(<QuestionReceipt interaction={resolved} />);
  first.unmount();
  const signInDetail =
    "Credential setup skipped — test run may stop at the login step.";
  const { container } = render(
    <QuestionReceipt
      interaction={JSON.parse(JSON.stringify(resolved))}
      inline
      credentialOutcomes={[
        {
          tone: "warn",
          title: "Sign-in skipped",
          meta: "test may stop at login",
          detail: signInDetail,
        },
      ]}
    />,
  );
  expect(screen.getByText("You answered 1 of 3 questions")).toBeTruthy();
  expect(screen.getByText("2 skipped")).toBeTruthy();
  expect(screen.getByText("Sign-in skipped")).toBeTruthy();
  expect(screen.queryByText(signInDetail)).toBeNull();
  expect(screen.queryByText("Selected:")).toBeNull();
  fireEvent.click(
    screen.getByRole("button", { name: /You answered 1 of 3 questions/ }),
  );
  expect(screen.queryByText("PDF")).toBeNull();
  const part = (id: string) =>
    within(container.querySelector(`[data-part-id="${id}"]`) as HTMLElement);
  expect(part("first").getByText("Skipped")).toBeTruthy();
  expect(part("third").getByText("Skipped")).toBeTruthy();
  expect(
    part("second")
      .getByText("CSV")
      .closest("[data-selected]")
      ?.getAttribute("data-selected"),
  ).toBe("true");
  expect(part("second").getByText("Zip it")).toBeTruthy();
  expect(part("second").getByText("Selected:")).toBeTruthy();
  expect(screen.getByText(signInDetail)).toBeTruthy();
});

it("counts an empty-string answer as answered, as the backend does", () => {
  render(
    <QuestionReceipt
      interaction={{
        ...asked,
        status: "resolved",
        response: {
          answers: [
            { part_id: "first", choice_id: "pdf" },
            { part_id: "second", choice_id: null, text: "" },
          ],
        },
      }}
    />,
  );
  expect(screen.getByText("You answered 2 questions")).toBeTruthy();
  fireEvent.click(
    screen.getByRole("button", { name: /You answered 2 questions/ }),
  );
  expect(screen.getByText("Sent with no text")).toBeTruthy();
  expect(screen.queryByText("Skipped")).toBeNull();
});

it("settles a lone skipped, dismissed, or interrupted question inline as one line that opens to what was asked, and docked as on main", () => {
  const { rerender } = render(
    <QuestionReceipt
      interaction={{
        ...asked,
        interaction_id: "skipped",
        status: "resolved",
        response: { skipped: true },
      }}
      inline
    />,
  );
  fireEvent.click(
    screen.getByRole("button", { name: /You skipped 2 questions/ }),
  );
  expect(screen.getAllByText("Skipped")).toHaveLength(2);
  rerender(
    <QuestionReceipt
      key="lone"
      interaction={{
        ...asked,
        interaction_id: "lone",
        parts: [asked.parts[0]!],
        status: "resolved",
        response: { skipped: true },
      }}
      inline
    />,
  );
  expect(screen.getByText("Skipped")).toBeTruthy();
  expect(screen.queryByText("Which format?")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: /Skipped/ }));
  expect(screen.getByText("Which format?")).toBeTruthy();
  rerender(
    <QuestionReceipt
      key="cancelled"
      interaction={{
        ...asked,
        interaction_id: "cancelled",
        status: "cancelled",
      }}
      inline
    />,
  );
  expect(screen.getByText("Dismissed, nothing sent")).toBeTruthy();
  expect(screen.queryByText("Which format?")).toBeNull();
  fireEvent.click(
    screen.getByRole("button", { name: /Dismissed, nothing sent/ }),
  );
  expect(screen.getAllByText("Which format?")).toHaveLength(2);
  expect(screen.queryByText("Skipped")).toBeNull();
  rerender(
    <QuestionReceipt
      key="interrupted"
      interaction={{
        ...asked,
        interaction_id: "interrupted",
        status: "interrupted",
      }}
      inline
    />,
  );
  expect(screen.getByText("Question interrupted")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: /Question interrupted/ }));
  expect(screen.getAllByText("Which format?")).toHaveLength(2);
  expect(screen.queryByRole("textbox")).toBeNull();
  rerender(
    <QuestionReceipt
      key="interrupted-moved"
      interaction={{
        ...asked,
        interaction_id: "interrupted",
        status: "interrupted",
      }}
      inline
    />,
  );
  expect(screen.getAllByText("Which format?")).toHaveLength(2);

  rerender(<QuestionReceipt interaction={{ ...asked, status: "cancelled" }} />);
  expect(screen.getByText("Question cancelled")).toBeTruthy();
  rerender(
    <QuestionReceipt
      interaction={{
        ...asked,
        parts: [asked.parts[0]!],
        status: "resolved",
        response: { skipped: true },
      }}
    />,
  );
  expect(screen.getByText("You skipped the question")).toBeTruthy();
  rerender(
    <QuestionReceipt
      key="docked"
      interaction={{
        ...asked,
        status: "resolved",
        response: { skipped: true },
      }}
    />,
  );
  fireEvent.click(
    screen.getByRole("button", { name: /You skipped 2 questions/ }),
  );
  expect(screen.getAllByText("Which format?")).toHaveLength(2);
  expect(screen.queryByText("Skipped")).toBeNull();
});

it("shows a whole-question reply without marking each part skipped", () => {
  render(
    <QuestionReceipt
      interaction={{
        ...asked,
        interaction_id: "replied",
        status: "resolved",
        response: { text: "Use whichever is smaller" },
      }}
      inline
    />,
  );
  fireEvent.click(screen.getByRole("button", { name: /You replied/ }));
  expect(screen.getByText("Use whichever is smaller")).toBeTruthy();
  expect(screen.queryByText("Skipped")).toBeNull();
});
