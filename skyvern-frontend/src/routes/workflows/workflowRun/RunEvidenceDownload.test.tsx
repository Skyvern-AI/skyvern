// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import axios, { AxiosError, type AxiosResponse } from "axios";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { RunEvidenceDownload } from "./RunEvidenceDownload";

let reply: Pick<AxiosResponse, "status" | "headers"> & { body: string };
let requested: string | undefined;

vi.mock("@/api/AxiosClient", () => ({
  getClient: async () =>
    axios.create({
      adapter: async (config) => {
        requested = config.url;
        const response: AxiosResponse = {
          data: new TextEncoder().encode(reply.body),
          status: reply.status,
          statusText: "",
          headers: reply.headers,
          config,
        };
        if (reply.status >= 400) {
          throw new AxiosError("failed", undefined, config, null, response);
        }
        return response;
      },
    }),
}));
vi.mock("@/hooks/useCredentialGetter", () => ({
  useCredentialGetter: () => null,
}));

const saved: { name: string; blob: Blob }[] = [];

beforeEach(() => {
  saved.length = 0;
  let blob: Blob | undefined;
  URL.createObjectURL = (value) => {
    blob = value as Blob;
    return "blob:test";
  };
  URL.revokeObjectURL = () => {};
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (
    this: HTMLAnchorElement,
  ) {
    saved.push({ name: this.download, blob: blob! });
  });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

async function download(): Promise<string | null> {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <RunEvidenceDownload workflowRunId="wr_1" />
    </QueryClientProvider>,
  );
  fireEvent.click(screen.getByRole("button", { name: "Download evidence" }));
  await screen.findByText(/saved/i);
  return screen.getByRole("status").textContent;
}

describe("evidence export", () => {
  it.each([
    [
      { "x-evidence-omitted-count": "0" },
      "Saved. Files you can't open are not included.",
    ],
    [
      { "x-evidence-omitted-count": "2" },
      "Saved, but 2 items were left out. manifest.json says why.",
    ],
    [{}, "Saved. Check manifest.json for anything that was left out."],
  ])(
    "saves the ZIP and reports what the server left out",
    async (headers, message) => {
      reply = { status: 200, headers, body: "zip-bytes" };

      expect(await download()).toBe(message);
      expect(requested).toBe("/ember/runs/wr_1/evidence");
      expect(saved.map((file) => [file.name, file.blob.size])).toEqual([
        ["wr_1-evidence.zip", "zip-bytes".length],
      ]);
    },
  );

  it("saves no file and shows the server's reason when the export fails", async () => {
    reply = {
      status: 413,
      headers: {},
      body: JSON.stringify({ detail: "The run records are too large." }),
    };

    expect(await download()).toBe(
      "Nothing was saved. The run records are too large.",
    );
    expect(saved).toEqual([]);
  });
});
