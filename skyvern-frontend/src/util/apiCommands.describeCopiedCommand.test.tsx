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
    expect(commands.powershell).not.toContain("Body    =");

    const body = {
      prompt:
        'Pay $100 "now" at $(Get-Date) `\nO\'Brien\u2019s \u2018note\u201a\u201b',
      enabled: true,
      steps: [
        { details: { label: "first" } },
        { details: { label: "second" } },
      ],
    };
    const { powershell } = generateApiCommands({
      method: "post",
      url: "https://api.example.test/v1/workflows?name=O'Brien",
      headers: { "x-o'name": "O'Brien" },
      body,
    });
    const encoded = powershell.match(/^ +Body += '(.*)'$/ms)?.[1];
    expect(encoded).toBeDefined();
    const json = encoded?.replace(/(['\u2018-\u201b])\1?/g, (pair) => {
      expect(pair).toHaveLength(2);
      return pair.charAt(0);
    });
    expect(JSON.parse(json ?? "")).toEqual(body);
    expect(powershell).toContain(
      "= 'https://api.example.test/v1/workflows?name=O''Brien'\n",
    );
    expect(powershell).toContain("= 'POST'\n");
    expect(powershell).toContain("'x-o''name' = 'O''Brien'\n");

    expect(getCopyableApiCredential("durable-key", null)).toBe("durable-key");
    expect(
      getCopyableApiCredential("ui-session-key", 1_893_456_789),
    ).toBeNull();
  });
});
