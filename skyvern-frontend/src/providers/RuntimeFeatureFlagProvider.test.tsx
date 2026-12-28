import { fireEvent, render, renderHook, screen } from "@testing-library/react";
import type { PropsWithChildren } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { useFeatureFlag } from "@/hooks/useFeatureFlag";
import { useRuntimeConfig } from "@/hooks/useRuntimeConfig";
import { useWorkflowTaggingEnabled } from "@/hooks/useWorkflowTaggingEnabled";
import { WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG } from "@/util/featureFlags";
import { RuntimeFeatureFlagProvider } from "./RuntimeFeatureFlagProvider";

vi.mock("@/hooks/useRuntimeConfig", () => ({
  useRuntimeConfig: vi.fn(),
}));

const useRuntimeConfigMock = vi.mocked(useRuntimeConfig);

function wrapper({ children }: PropsWithChildren) {
  return <RuntimeFeatureFlagProvider>{children}</RuntimeFeatureFlagProvider>;
}

describe("RuntimeFeatureFlagProvider", () => {
  beforeEach(() => {
    useRuntimeConfigMock.mockReturnValue({
      data: {
        code_block_access: true,
        workflow_integration_updates_enabled: true,
      },
    } as ReturnType<typeof useRuntimeConfig>);
  });

  it("exposes the OSS runtime value for CODE_BLOCK_ACCESS", () => {
    const { result } = renderHook(() => useFeatureFlag("CODE_BLOCK_ACCESS"), {
      wrapper,
    });

    expect(result.current).toBe(true);
    expect(
      renderHook(
        () => useFeatureFlag(WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG),
        {
          wrapper,
        },
      ).result.current,
    ).toBe(true);
  });

  it("keeps code authoring unavailable when runtime execution access is disabled", () => {
    useRuntimeConfigMock.mockReturnValue({
      data: {
        code_block_access: false,
        workflow_integration_updates_enabled: false,
      },
    } as ReturnType<typeof useRuntimeConfig>);

    const { result } = renderHook(() => useFeatureFlag("CODE_BLOCK_ACCESS"), {
      wrapper,
    });

    expect(result.current).toBe(false);
    expect(
      renderHook(
        () => useFeatureFlag(WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG),
        {
          wrapper,
        },
      ).result.current,
    ).toBe(false);
  });

  it("keeps workflow tagging on, since the OSS backend never gates it", () => {
    useRuntimeConfigMock.mockReturnValue({
      data: undefined,
    } as ReturnType<typeof useRuntimeConfig>);

    const { result } = renderHook(() => useWorkflowTaggingEnabled(), {
      wrapper,
    });

    expect(result.current).toBe(true);
  });

  it("leaves unrelated cloud feature flags unresolved", () => {
    const { result } = renderHook(() => useFeatureFlag("SOME_CLOUD_FLAG"), {
      wrapper,
    });

    expect(result.current).toBeUndefined();
    expect(
      renderHook(() =>
        useFeatureFlag(WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG),
      ).result.current,
    ).toBeUndefined();
  });

  it("leaves runtime flags unresolved while config is loading", () => {
    useRuntimeConfigMock.mockReturnValue({
      data: undefined,
      isFetched: false,
    } as ReturnType<typeof useRuntimeConfig>);

    const { result } = renderHook(() => useFeatureFlag("CODE_BLOCK_ACCESS"), {
      wrapper,
    });

    expect(result.current).toBeUndefined();

    function Editor() {
      const flag = useFeatureFlag(WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG);
      return flag === undefined ? (
        <div>Loading</div>
      ) : (
        <input aria-label="Draft" />
      );
    }
    const tree = () => (
      <RuntimeFeatureFlagProvider>
        <Editor />
      </RuntimeFeatureFlagProvider>
    );
    const view = render(tree());
    expect(screen.getByText("Loading")).toBeTruthy();
    useRuntimeConfigMock.mockReturnValue({
      data: undefined,
      isFetched: true,
      isError: true,
    } as ReturnType<typeof useRuntimeConfig>);
    view.rerender(tree());
    const draft = screen.getByLabelText("Draft") as HTMLInputElement;
    fireEvent.change(draft, { target: { value: "unsaved" } });
    useRuntimeConfigMock.mockReturnValue({
      data: undefined,
      isFetched: true,
      isPending: true,
    } as ReturnType<typeof useRuntimeConfig>);
    view.rerender(tree());
    expect(screen.getByLabelText("Draft")).toBe(draft);
    expect(draft.value).toBe("unsaved");
    useRuntimeConfigMock.mockReturnValue({ data: {} } as ReturnType<
      typeof useRuntimeConfig
    >);
    view.rerender(tree());
    expect(screen.getByLabelText("Draft")).toBe(draft);
    expect(draft.value).toBe("unsaved");
    useRuntimeConfigMock.mockReturnValue({
      data: { workflow_integration_updates_enabled: true },
      isFetched: true,
    } as ReturnType<typeof useRuntimeConfig>);
    view.rerender(tree());
    expect(screen.getByLabelText("Draft")).toBe(draft);
    expect(draft.value).toBe("unsaved");
  });
});
