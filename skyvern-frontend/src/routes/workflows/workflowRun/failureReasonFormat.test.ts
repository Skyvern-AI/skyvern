import { parseAccountRefusal } from "./accountRefusal";
import { describe, expect, test } from "vitest";

import {
  failureDetailIsLong,
  formatFailureReason,
} from "./failureReasonFormat";

describe("formatFailureReason", () => {
  test("leads with the inner cause of a nested block failure", () => {
    const raw =
      "login block failed. failure reason: Max retries per step (3) exceeded. " +
      "Possible failure reasons: … website is currently down for maintenance …";
    const title = "Couldn't use the Google account “Reports”";
    const cause = "Dana Lee connected it for their own runs only.";
    const fix =
      "pick an account that everyone in your organization can use, or ask Dana Lee to share this one.";
    const refusal =
      "Couldn't use the Google account.\n" +
      "Fix: pick one that everyone in your organization can use, or ask its owner to share it, " +
      "or to save the workflow and run it in the app.\n" +
      "Account: “Reports”, connected by Dana Lee for their own runs only.\n" +
      "credential_id 'goac_1' can't be used by this run: this Google account is personal, so only runs started by the person who connected it, on a version of the workflow they saved, can use it. If you connected it, open and save the workflow, then run it again. Runs started with an API key, or by a schedule made with one, need an account shared with the organization: the person who connected it chooses Share with organization on the Integrations page.";
    for (const reason of [
      refusal,
      "google_sheets_write block failed. failure reason: " + refusal,
      "gmail block terminated. Reason: " + refusal.replace(/\n/g, "\\n"),
      "Failed to send downloaded file(s) to google_drive: " + refusal,
      "send_email block failed. failure reason: " +
        refusal +
        " Nothing was sent.",
    ]) {
      expect(parseAccountRefusal(reason)).toEqual({ title, cause, fix });
    }
    expect(parseAccountRefusal(refusal.replace("Rep", "\\new "))?.title).toBe(
      title.replace("Rep", "\\new "),
    );
    expect(
      parseAccountRefusal(refusal.replace("Dana Lee", "its owner")),
    ).toEqual({
      title,
      cause: "The person who connected it keeps it for their own runs.",
      fix: fix.replace("Dana Lee", "that person"),
    });
    expect(parseAccountRefusal(raw)).toBeNull();
    expect(
      parseAccountRefusal(refusal.replace("ask its owner", "wait")),
    ).toBeNull();
    expect(formatFailureReason(raw)).toEqual({
      headline: "Max retries per step (3) exceeded",
      detail:
        "Max retries per step (3) exceeded. " +
        "Possible failure reasons: … website is currently down for maintenance …",
    });
  });

  test("leads with the error code of a terminated block", () => {
    expect(
      formatFailureReason(
        "navigation block terminated. Reason: DATA_UNAVAILABLE: …",
      ),
    ).toEqual({
      headline: "DATA_UNAVAILABLE: …",
      detail: "DATA_UNAVAILABLE: …",
    });
  });

  test("leads with the cause of a timed-out block", () => {
    expect(
      formatFailureReason(
        "navigation block timed out. Reason: Page did not load within 60 seconds",
      ).headline,
    ).toBe("Page did not load within 60 seconds");
  });

  test("keeps a non-block wrapper as the headline", () => {
    expect(
      formatFailureReason(
        "Setup workflow failed. failure reason: Browser session could not be created. Retry later.",
      ),
    ).toEqual({
      headline: "Setup workflow failed",
      detail: "Browser session could not be created. Retry later.",
    });
  });

  test("keeps an unsplittable cause reachable as the detail", () => {
    const cause =
      "Invalid template: unexpected end of template, expected 'end of print statement' while rendering {{ parameters.account_number | default(missing_value) }}";
    expect(
      formatFailureReason(`task block failed. failure reason: ${cause}`),
    ).toEqual({
      headline: cause,
      detail: cause,
    });
  });

  test("unescapes literal \\n sequences into real line breaks", () => {
    const raw =
      "task block failed. failure reason: Timeout 30000ms exceeded.\\nCall log:\\n - waiting";
    expect(formatFailureReason(raw)).toEqual({
      headline: "Timeout 30000ms exceeded",
      detail: "Timeout 30000ms exceeded.\nCall log:\n - waiting",
    });
  });

  test("falls back to a first-sentence headline for generic prose", () => {
    const raw =
      "Login page rejected the credentials. The site returned a 403 after the second attempt and locked the account form.";
    expect(formatFailureReason(raw)).toEqual({
      headline: "Login page rejected the credentials",
      detail:
        "The site returned a 403 after the second attempt and locked the account form.",
    });
  });

  test("keeps a short single-sentence reason as the headline alone", () => {
    expect(formatFailureReason("Login page rejected the credentials")).toEqual({
      headline: "Login page rejected the credentials",
      detail: null,
    });
  });

  test("does not split on periods inside URLs or decimals", () => {
    const raw = "Navigation to https://example.com/checkout timed out";
    expect(formatFailureReason(raw).headline).toBe(raw);
  });
});

describe("failureDetailIsLong", () => {
  test("flags payloads the three-line clamp would cut", () => {
    expect(failureDetailIsLong("x".repeat(221))).toBe(true);
    expect(failureDetailIsLong("a\nb\nc\nd")).toBe(true);
    expect(failureDetailIsLong("short detail")).toBe(false);
  });
});
