// @vitest-environment jsdom

import { fireEvent, render, waitFor } from "@testing-library/react";
import { AxiosError, type AxiosResponse } from "axios";
import { describe, expect, it, vi } from "vitest";

import { runDownloadRefresh } from "@/routes/workflows/workflowRun/blockDownloadedFiles";

import { ArtifactDownloadLink } from "./ArtifactDownloadLink";

const { freshMock, mintMock } = vi.hoisted(() => ({
  freshMock: vi.fn(),
  mintMock: vi.fn(),
}));

vi.mock("@/api/artifactUrls", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/artifactUrls")>()),
  freshArtifactUrl: freshMock,
  mintSignedArtifactUrl: mintMock,
}));

vi.mock("@/hooks/useCredentialGetter", () => ({
  useCredentialGetter: () => null,
}));

const ARTIFACT_URL =
  "https://api.skyvern.com/v1/artifacts/a_dl/content?expiry=1&kid=k&sig=s";
const MINTED_URL =
  "https://api.skyvern.com/v1/artifacts/a_dl/content?expiry=2&kid=k&sig=fresh";
const LEGACY_URL =
  "https://bucket.s3.amazonaws.com/file.pdf?X-Amz-Signature=abc";

describe("ArtifactDownloadLink", () => {
  it.each([
    "minted artifact",
    "refreshed run file",
    "partial run listing",
    "failed run listing",
    "null run listing",
  ] as const)(
    "resolves a blank tab opened in the click gesture for a %s",
    async (scenario) => {
      const isArtifact = scenario === "minted artifact";
      const unknown = !isArtifact && scenario !== "refreshed run file";
      const runUrl = ARTIFACT_URL.replace("a_dl", "s3-download-fixture");
      const refreshedRunUrl = runUrl
        .replace("fixture", "renewed")
        .replace("expiry=1", "expiry=4102444800");
      const href = isArtifact ? ARTIFACT_URL : runUrl;
      const file = {
        url: runUrl,
        filename: "file.pdf",
        checksum: "fixture-file-hash",
        file_size: 10,
        modified_at: null,
        artifact_id: null,
      };
      const unrelated = {
        ...file,
        url: MINTED_URL,
        checksum: "different-checksum",
      };
      const healthy = [unrelated, { ...file, url: refreshedRunUrl }];
      const refetch = vi
        .fn()
        .mockResolvedValueOnce({
          isError: scenario === "failed run listing",
          data: {
            downloaded_files:
              scenario === "partial run listing"
                ? [unrelated]
                : scenario === "null run listing"
                  ? null
                  : healthy,
          },
        })
        .mockResolvedValue({
          isError: false,
          data: { downloaded_files: healthy },
        });
      const refreshHref = runDownloadRefresh(href, file, refetch);
      freshMock.mockResolvedValue(MINTED_URL);
      const fakeTab = {
        location: { href: "" },
        opener: {},
        closed: false,
        close() {
          this.closed = true;
        },
      };
      const openSpy = vi
        .spyOn(window, "open")
        .mockReturnValue(fakeTab as unknown as Window);

      const { container } = render(
        <ArtifactDownloadLink
          href={href}
          refreshHref={refreshHref}
          target="_blank"
        >
          file.pdf
        </ArtifactDownloadLink>,
      );
      const anchor = container.querySelector("a")!;
      const notPrevented = fireEvent.click(anchor);

      expect(notPrevented).toBe(false);
      // Opened before the mint resolves, or popup blockers kill it.
      expect(openSpy).toHaveBeenCalledWith("", "_blank");
      expect(fakeTab.opener).toBeNull();
      await waitFor(() => {
        expect(fakeTab.location.href).toBe(
          unknown ? "" : isArtifact ? MINTED_URL : refreshedRunUrl,
        );
        expect(fakeTab.closed).toBe(unknown);
      });
      if (unknown) {
        const retry = container.querySelector("a");
        expect(retry).toBe(anchor);
        fakeTab.closed = false;
        fireEvent.click(retry!);
        await waitFor(() =>
          expect(fakeTab.location.href).toBe(refreshedRunUrl),
        );
        expect(fakeTab.closed).toBe(false);
      }
      openSpy.mockRestore();
    },
  );

  it.each([
    { name: "a rejected legacy refresh", href: LEGACY_URL, fallback: true },
    {
      name: "a legacy refresh that resolves null",
      href: LEGACY_URL,
      empty: true,
    },
    { name: "a rejected registered artifact refresh", href: ARTIFACT_URL },
    {
      name: "a rejected sealed rowless artifact refresh",
      href: ARTIFACT_URL.replace("a_dl", "s3-download-fixture"),
    },
  ])("settles the popup after $name", async ({ href, empty, fallback }) => {
    const refreshHref = empty
      ? vi.fn().mockResolvedValue(null)
      : vi.fn().mockRejectedValue(new Error("Refresh failed"));
    const tab = { location: { href: "" }, opener: {}, close: vi.fn() };
    const open = vi
      .spyOn(window, "open")
      .mockReturnValue(tab as unknown as Window);
    try {
      const { getByRole } = render(
        <ArtifactDownloadLink
          href={href}
          refreshHref={refreshHref}
          target="_blank"
        >
          file.pdf
        </ArtifactDownloadLink>,
      );
      expect(fireEvent.click(getByRole("link", { name: "file.pdf" }))).toBe(
        false,
      );
      expect(refreshHref).toHaveBeenCalledOnce();
      if (fallback) {
        await waitFor(() => expect(tab.location.href).toBe(href));
        expect(tab.close).not.toHaveBeenCalled();
      } else {
        await waitFor(() => expect(tab.close).toHaveBeenCalledOnce());
        expect(tab.location.href).toBe("");
      }
    } finally {
      open.mockRestore();
    }
  });

  it("navigates in the same tab if a legacy refresh rejects and the popup is blocked", async () => {
    const originalUrl = window.location.href;
    const href = "#legacy-download";
    const refreshHref = vi.fn().mockRejectedValue(new Error("Refresh failed"));
    const open = vi.spyOn(window, "open").mockReturnValue(null);
    try {
      const { getByRole } = render(
        <ArtifactDownloadLink
          href={href}
          refreshHref={refreshHref}
          target="_blank"
        >
          file.pdf
        </ArtifactDownloadLink>,
      );
      expect(fireEvent.click(getByRole("link", { name: "file.pdf" }))).toBe(
        false,
      );
      expect(open).toHaveBeenCalledWith("", "_blank");
      await waitFor(() => expect(window.location.hash).toBe(href));
    } finally {
      open.mockRestore();
      window.history.replaceState(null, "", originalUrl);
    }
  });

  it.each([404, 410, 403, 503])(
    "only removes the artifact ID button after a definitive mint response (%s)",
    async (status) => {
      const gone = status === 404 || status === 410;
      const error = new AxiosError(
        "Mint failed",
        undefined,
        undefined,
        undefined,
        {
          status,
        } as AxiosResponse,
      );
      const tab = { location: { href: "" }, opener: null, close: vi.fn() };
      const open = vi
        .spyOn(window, "open")
        .mockReturnValue(tab as unknown as Window);
      mintMock
        .mockRejectedValueOnce(error)
        .mockResolvedValueOnce({ signed_url: MINTED_URL });
      try {
        const { getByRole, queryByRole, queryByText } = render(
          <ArtifactDownloadLink artifactId="a_fixture">
            file.pdf
          </ArtifactDownloadLink>,
        );
        fireEvent.click(getByRole("button", { name: "file.pdf" }));
        await waitFor(() => expect(tab.close).toHaveBeenCalled());
        if (gone) {
          expect(queryByRole("button", { name: "file.pdf" })).toBeNull();
          expect(queryByText("file.pdf (no longer available)")).not.toBeNull();
        } else {
          fireEvent.click(getByRole("button", { name: "file.pdf" }));
          await waitFor(() => expect(tab.location.href).toBe(MINTED_URL));
        }
      } finally {
        open.mockRestore();
        mintMock.mockReset();
      }
    },
  );

  it("keeps native behavior for non-artifact hrefs (rel semantics, no blank tab)", () => {
    freshMock.mockClear();
    const openSpy = vi.spyOn(window, "open");
    const { container } = render(
      <ArtifactDownloadLink
        href={LEGACY_URL}
        target="_blank"
        rel="noopener noreferrer"
      >
        file.pdf
      </ArtifactDownloadLink>,
    );
    const anchor = container.querySelector("a")!;
    const notPrevented = fireEvent.click(anchor);

    expect(notPrevented).toBe(true);
    expect(openSpy).not.toHaveBeenCalled();
    expect(freshMock).not.toHaveBeenCalled();
    openSpy.mockRestore();
  });

  it("keeps native behavior for modified clicks", () => {
    freshMock.mockClear();
    const { container } = render(
      <ArtifactDownloadLink href={ARTIFACT_URL}>file.pdf</ArtifactDownloadLink>,
    );
    const anchor = container.querySelector("a")!;
    const notPrevented = fireEvent.click(anchor, { metaKey: true });

    expect(notPrevented).toBe(true);
    expect(freshMock).not.toHaveBeenCalled();
  });
});
