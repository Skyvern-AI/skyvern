import { describe, expect, it } from "vitest";
import {
  buildTemplateGuidanceMessage,
  withoutTemplateViaParam,
} from "./templateGuidance";

type Input = Parameters<typeof buildTemplateGuidanceMessage>[0];

const withParams = (parameters: unknown[], description: string | null = null) =>
  ({
    title: "Invoice Downloading",
    description,
    workflow_definition: { parameters, blocks: [] },
  }) as unknown as Input;

describe("buildTemplateGuidanceMessage", () => {
  it("is the agent's own description, and says nothing in its place", () => {
    const does = "Lists every product on a page with its price.";
    const website = { parameter_type: "workflow", key: "website_url" };
    expect(buildTemplateGuidanceMessage(withParams([website], does))).toBe(
      does,
    );
    expect(buildTemplateGuidanceMessage(withParams([website]))).toBe("");
  });

  it("speaks of passwords only where there is a chat and a login is missing", () => {
    const login = { parameter_type: "credential", key: "login" };
    expect(buildTemplateGuidanceMessage(withParams([login]))).toBe(
      "Never share a password in chat.",
    );
    expect(
      buildTemplateGuidanceMessage(withParams([login]), { original: true }),
    ).toBe("");
    const sample = {
      parameter_type: "workflow",
      key: "website_url",
      default_value: "https://www.skyvern.com/demo/telecom/simple-portal/",
    };
    expect(buildTemplateGuidanceMessage(withParams([sample, login]))).toBe("");
  });
});

describe("withoutTemplateViaParam", () => {
  it("drops only via=template", () => {
    expect(withoutTemplateViaParam("?via=template&panes=ember")).toBe(
      "?panes=ember",
    );
    expect(withoutTemplateViaParam("?via=discover")).toBe("?via=discover");
  });
});
