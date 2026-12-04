// @vitest-environment jsdom

import { describe, expect, it } from "vitest";

import {
  API_KEY_PLACEHOLDER,
  describeCopiedCommand,
  generateApiCommands,
  getCopyableApiCredential,
} from "./apiCommands";

describe("describeCopiedCommand", () => {
  it("copies placeholder commands with replacement instructions", () => {
    expect(describeCopiedCommand("PowerShell")).toBe(
      "The PowerShell command has been copied to your clipboard.",
    );
    const commands = generateApiCommands({
      method: "GET",
      url: "https://api.example.test/v1/workflows",
      headers: { "x-api-key": API_KEY_PLACEHOLDER },
    });
    expect(commands.curl).toMatch(/^# Replace <your-api-key>/);
    expect(commands.powershell).toMatch(/^# Replace <your-api-key>/);
    expect(getCopyableApiCredential("durable-key", null)).toBe("durable-key");
    expect(
      getCopyableApiCredential("ui-session-key", 1_893_456_789),
    ).toBeNull();
  });
});
