import { expect, it } from "vitest";
import {
  countedTrackItems,
  parseOnboardingTrack,
  REWARD_TRACK_KEYS,
  TRACK_KEYS,
} from "./useOnboardingTrack";

const validTrack = () => ({
  version: "onboarding_track_v1",
  state: "active",
  arm: "treatment",
  completed_count: 1,
  total_count: 8,
  items: TRACK_KEYS.map((key, index) => ({
    key,
    completed_at: index === 0 ? "2026-09-01T00:00:00Z" : null,
    verification:
      key === "github_starred" ||
      key === "discord_joined" ||
      key === "social_followed"
        ? "self"
        : "server",
  })),
});

it("accepts a well-formed track", () => {
  expect(parseOnboardingTrack(validTrack())?.completed_count).toBe(1);
});

it("accepts the activation-rewards layout with its credit totals", () => {
  const parsed = parseOnboardingTrack({
    ...validTrack(),
    total_count: REWARD_TRACK_KEYS.length,
    items: REWARD_TRACK_KEYS.map((key, index) => ({
      key,
      completed_at: index === 0 ? "2026-09-01T00:00:00Z" : null,
      verification:
        key === "github_starred" || key === "discord_joined"
          ? "self"
          : "server",
      reward_credits: 100,
      reward_state: index === 0 ? "granted" : "unearned",
    })),
    reward_credits_earned: 100,
    reward_credits_cap: 1000,
  });
  expect(parsed?.items[0]).toMatchObject({
    key: "questionnaire_completed",
    reward_state: "granted",
  });
  expect(parsed?.reward_credits_earned).toBe(100);
  expect(parsed?.reward_credits_cap).toBe(1000);
});

it("accepts only the server-verified second-agent ninth row", () => {
  const track = validTrack();
  const ninth = {
    ...track,
    total_count: 9,
    items: [
      ...track.items,
      {
        key: "second_agent_run",
        completed_at: null,
        verification: "server",
      },
    ],
  };
  expect(parseOnboardingTrack(ninth)?.total_count).toBe(9);
  expect(
    parseOnboardingTrack({
      ...ninth,
      items: [...track.items, { ...ninth.items[8], key: "wrong" }],
    }),
  ).toBeNull();
  expect(parseOnboardingTrack({ ...ninth, total_count: 8 })).toBeNull();
});

it("rejects the retired six-key shape", () => {
  const track = validTrack();
  expect(
    parseOnboardingTrack({
      ...track,
      total_count: 6,
      items: track.items.filter(
        (item) => item.key !== "mcp_installed" && item.key !== "github_starred",
      ),
    }),
  ).toBeNull();
});

it("rejects a count that disagrees with the rows", () => {
  expect(
    parseOnboardingTrack({ ...validTrack(), completed_count: 2 }),
  ).toBeNull();
});

it("rejects rows out of the fixed order", () => {
  const track = validTrack();
  [track.items[0], track.items[1]] = [track.items[1]!, track.items[0]!];
  expect(parseOnboardingTrack(track)).toBeNull();
});

it("rejects a server row that claims self attestation", () => {
  const track = validTrack();
  track.items[0]!.verification = "self";
  expect(parseOnboardingTrack(track)).toBeNull();
});

it("rejects an impossible completion date", () => {
  const track = validTrack();
  track.items[0]!.completed_at = "2026-02-30T00:00:00Z";
  expect(parseOnboardingTrack(track)).toBeNull();
});

it("counts only production rows and drops a locked credential row", () => {
  const track = parseOnboardingTrack(validTrack())!;
  expect(countedTrackItems(track, true).map((row) => row.key)).toEqual([
    "first_scheduled_run",
    "first_api_run",
    "mcp_installed",
    "credential_saved",
  ]);
  expect(countedTrackItems(track, false).map((row) => row.key)).toEqual([
    "first_scheduled_run",
    "first_api_run",
    "mcp_installed",
  ]);
});

it("rejects a date-only completion timestamp", () => {
  const track = validTrack();
  track.items[0]!.completed_at = "2026-09-01";
  expect(parseOnboardingTrack(track)).toBeNull();
});

// Reject malformed or contradictory server payloads before any surface renders.
it.each([
  ["null envelope", null],
  ["wrong version", { ...validTrack(), version: "unknown" }],
  ["unknown state", { ...validTrack(), state: "unknown" }],
  ["unknown arm", { ...validTrack(), arm: "unknown" }],
  ["missing items", { ...validTrack(), items: null }],
  [
    "non-object row",
    { ...validTrack(), items: [null, ...validTrack().items.slice(1)] },
  ],
  ["incomplete completed state", { ...validTrack(), state: "completed" }],
  [
    "complete active state",
    {
      ...validTrack(),
      completed_count: 8,
      items: validTrack().items.map((item) => ({
        ...item,
        completed_at: "2026-09-01T00:00:00Z",
      })),
    },
  ],
])("rejects %s", (_, payload) => {
  expect(parseOnboardingTrack(payload)).toBeNull();
});
