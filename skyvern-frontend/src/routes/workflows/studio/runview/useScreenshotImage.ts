import { useEffect, useRef, useState } from "react";
import { useArtifactImageSrc } from "@/hooks/useArtifactImageSrc";
import { getImageURL } from "@/routes/tasks/detail/artifactUtils";
import type { HeroSelection } from "./HeroScreenshot";
import { useHeroScreenshot } from "./useHeroScreenshot";

const PRIMARY_RETRY_MS = 5000;

export function useScreenshotImage(
  selection: HeroSelection | null,
  running: boolean,
) {
  const {
    screenshot: primary,
    fallbackScreenshot,
    isLoading,
  } = useHeroScreenshot(selection, running);
  const [failedPrimaryId, setFailedPrimaryId] = useState<string | null>(null);
  const retriedPrimaryIds = useRef(new Set<string>());
  const primaryId = primary?.artifact_id ?? null;
  const canFallBack =
    fallbackScreenshot !== undefined &&
    fallbackScreenshot.artifact_id !== primary?.artifact_id;
  const latched = canFallBack && failedPrimaryId === primaryId;
  const loaded = latched ? fallbackScreenshot : primary;
  // While a run goes on, each answer signs the address of the same picture anew. Only one that doesn't load needs it.
  const [kept, setKept] = useState(loaded);
  const { src, onImageError, imageFailed } = useArtifactImageSrc(kept);
  if (
    kept !== loaded &&
    (imageFailed || kept?.artifact_id !== loaded?.artifact_id)
  )
    setKept(loaded);
  // An at-failure capture can be listed before its upload finishes; show the prior action shot in the same render.
  const primaryFailed = imageFailed && canFallBack && !latched;
  const screenshot = primaryFailed ? fallbackScreenshot : loaded;

  useEffect(() => {
    if (primaryFailed && primaryId) {
      setFailedPrimaryId(primaryId);
    }
  }, [primaryFailed, primaryId]);

  // The upload may still finish, so give a latched primary one more chance.
  useEffect(() => {
    if (
      !failedPrimaryId ||
      failedPrimaryId !== primaryId ||
      retriedPrimaryIds.current.has(failedPrimaryId)
    ) {
      return;
    }
    const timer = setTimeout(() => {
      retriedPrimaryIds.current.add(failedPrimaryId);
      setFailedPrimaryId(null);
    }, PRIMARY_RETRY_MS);
    return () => clearTimeout(timer);
  }, [failedPrimaryId, primaryId]);

  return {
    primaryId,
    screenshot,
    isLoading,
    src: primaryFailed && screenshot ? getImageURL(screenshot) : src,
    onImageError,
    imageFailed: imageFailed && !primaryFailed,
  };
}
