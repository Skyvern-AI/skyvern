import { act, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { useEmberHeaderStore } from "@/store/useEmberHeaderStore";

import { EmberActiveDot, EmberPaneControls } from "./EmberPaneHeader";

const noop = () => {};

function registerControls(navigationLockedReason: string | null) {
  useEmberHeaderStore.setState({
    controls: {
      workflowPermanentId: "wpid_1",
      currentChatId: "chat-1",
      onSelectChat: noop,
      onNewChat: noop,
      disabled: navigationLockedReason !== null,
      newChatDisabled: navigationLockedReason !== null,
      navigationLockedReason,
      usedSkyvernSkill: false,
      usedSkillCount: 0,
    },
  });
}

describe("EmberPaneControls", () => {
  it("names a locked control by its action and gives its reason as a description a keyboard reaches", async () => {
    const reason = "Ember couldn't confirm whether an Accept already saved.";
    registerControls(reason);
    render(
      <TooltipProvider>
        <EmberPaneControls />
      </TooltipProvider>,
    );

    for (const name of ["New chat", "History"]) {
      const button = screen.getByRole("button", { name, description: reason });
      expect(button.matches(":disabled")).toBe(true);
      // A disabled button swallows the pointer and focus events its own tooltip
      // trigger needs, so the reason has to hang off a focusable wrapper.
      const wrapper = button.closest<HTMLElement>("[tabindex='0']");
      expect(wrapper).not.toBeNull();
      const describedBy = wrapper!.getAttribute("aria-describedby");
      const description = describedBy && document.getElementById(describedBy);
      expect(description && description.textContent).toBe(reason);
      // Read by assistive tech only; it must never print beside the control.
      expect(description && description.hidden).toBe(true);

      act(() => wrapper!.focus());
      expect((await screen.findByRole("tooltip")).textContent).toBe(reason);
      act(() => wrapper!.blur());
    }
  });
});

describe("Ember pane waiting signal", () => {
  it("carries a pending question on the status dot instead of a header label", () => {
    useEmberHeaderStore.setState({ attention: "question" });
    render(<EmberActiveDot />);

    const dot = screen.getByRole("img", { name: "Ember needs your answer" });
    expect(dot.getAttribute("title")).toBe("Ember needs your answer");
    expect(dot.className).toContain("bg-amber-500");
    expect(
      screen.queryByText(/needs your answer/i, {
        selector: "span:not([role])",
      }),
    ).toBeNull();

    act(() => useEmberHeaderStore.setState({ attention: null }));
    expect(
      screen.getByRole("img", { name: "Ember session active" }).className,
    ).toContain("bg-success");
  });
});
