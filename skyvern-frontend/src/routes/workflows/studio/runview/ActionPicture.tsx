import {
  type ReactNode,
  useCallback,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import type { ActionsApiResponse } from "@/api/types";
import { Skeleton } from "@/components/ui/skeleton";
import { useVisibleOnce } from "@/hooks/useVisibleOnce";
import { cn } from "@/util/utils";
import {
  actionShot,
  groupPreviews,
  marksOn,
  pageCrop,
  pictureCrop,
  type Box,
  type Size,
} from "./pictureCrop";
import type { HeroSelection } from "./HeroScreenshot";
import { usePageColumns } from "./usePageColumns";
import { useScreenshotImage } from "./useScreenshotImage";
import { Address } from "./OpenedPage";

type PageProps = {
  height?: number;
  formBoxes?: Box[];
  cropPage?: boolean;
};

type PictureProps = PageProps & {
  selection: HeroSelection;
  running: boolean;
  label: string;
  ratio?: number;
  heading?: string;
  address?: string | null;
  hostOnly?: boolean;
  actions?: ActionsApiResponse[];
  framed?: boolean;
  activeId?: string | null;
  preload?: boolean;
  openAction?: () => void;
  fallback?: ReactNode;
};

type LayerProps = PageProps & {
  width: number;
  ratio: number;
  actions: ActionsApiResponse[];
  framed?: boolean;
  activeId?: string | null;
  group?: boolean;
  requested: boolean;
  shown: boolean;
  layerId: string;
  onReady: (id: string | undefined) => void;
};

function usePictureWidth() {
  const [width, setWidth] = useState(0);
  const observer = useRef<ResizeObserver>();
  const ref = useCallback((element: HTMLButtonElement | null) => {
    observer.current?.disconnect();
    if (!element) return;
    const measure = () => setWidth(element.clientWidth);
    measure();
    if (typeof ResizeObserver === "undefined") return;
    observer.current = new ResizeObserver(measure);
    observer.current.observe(element);
  }, []);
  return [ref, width] as const;
}

function PictureMarks({
  marks,
  crop,
  width,
  activeId,
  thin,
}: {
  marks: ReturnType<typeof marksOn>;
  crop: Box;
  width: number;
  activeId?: string | null;
  thin?: boolean;
}) {
  const scale = width / crop.width;
  const outside =
    scale <= 0.5
      ? "before:-inset-[2px] before:rounded-md"
      : "before:-inset-[4px] before:rounded-lg";
  const aroundCode = thin
    ? "before:-inset-[3.5px] before:rounded-md"
    : "before:-inset-[5px] before:rounded-lg";
  return marks.map((mark) => (
    <span
      key={mark.id}
      className={cn(
        "absolute transition-opacity duration-150 before:absolute before:border-orange-500 before:shadow-[0_0_0_1px_white,inset_0_0_0_1px_white] motion-reduce:transition-none",
        thin ? "before:border-[1.5px]" : "before:border-[3px]",
        // Inside a field, because its label can stand right above it. Around the boxes of a code, to leave their edges.
        mark.code
          ? aroundCode
          : mark.field
            ? "before:inset-px before:rounded"
            : outside,
        activeId && activeId !== mark.id && "opacity-20",
      )}
      style={{
        left: ((mark.x - crop.x) / crop.width) * 100 + "%",
        top: ((mark.y - crop.y) / crop.height) * 100 + "%",
        width: (mark.width / crop.width) * 100 + "%",
        height: (mark.height / crop.height) * 100 + "%",
      }}
    >
      {mark.pointer && (
        <svg
          aria-hidden="true"
          viewBox="0 0 28 31"
          className="absolute w-6 fill-orange-500 stroke-white drop-shadow"
          style={{
            // At the lower right corner, and whole at the picture's edge.
            left: Math.min(
              mark.width * scale - 4,
              (crop.x + crop.width - mark.x) * scale - 24,
            ),
            top: Math.min(
              mark.height * scale - 4,
              (crop.y + crop.height - mark.y) * scale - 27,
            ),
          }}
        >
          <path
            d="M2 2 25 18 14 19 9 28Z"
            strokeWidth="2.1"
            strokeLinejoin="round"
          />
        </svg>
      )}
    </span>
  ));
}

function PictureLayer({
  image: { screenshot, src, onImageError, imageFailed },
  width,
  ratio,
  height,
  formBoxes,
  cropPage = height !== undefined && !formBoxes,
  actions,
  framed = true,
  activeId,
  group = false,
  requested,
  shown,
  layerId,
  onReady,
}: LayerProps & { image: ReturnType<typeof useScreenshotImage> }) {
  const [size, setSize] = useState<Size & { src: string }>();
  const marks =
    size && size.src === src && screenshot
      ? marksOn(actions, screenshot.artifact_id, size)
      : [];
  const measureColumns = !formBoxes && (cropPage || marks.length > 0);
  const columns = usePageColumns(measureColumns ? src : undefined);
  const ready =
    size !== undefined &&
    size.src === src &&
    width > 0 &&
    (!measureColumns || columns !== undefined);
  useLayoutEffect(() => {
    if (requested && ready && !shown) onReady(layerId);
    if (height && shown && !ready) onReady(undefined);
  }, [requested, ready, shown, onReady, layerId, height]);

  if (!screenshot || screenshot.archived || !src || imageFailed) return null;
  const crop = !ready
    ? null
    : cropPage && columns
      ? pageCrop(size, columns, width, ratio)
      : pictureCrop(
          size,
          formBoxes ?? marks,
          width,
          ratio,
          formBoxes ? "login" : group ? "group" : "action",
          columns,
        );
  // Keep the outgoing layer opaque underneath the incoming one for the full fade.
  return (
    <span
      aria-hidden
      hidden={height !== undefined && !ready}
      className={cn(
        "pointer-events-none absolute inset-0 motion-safe:transition-opacity motion-reduce:transition-none",
        shown
          ? "z-10 duration-150"
          : "opacity-0 duration-0 motion-safe:delay-150",
      )}
    >
      <img
        alt=""
        src={src}
        onError={onImageError}
        onLoad={({ currentTarget }) =>
          setSize({
            src,
            width: currentTarget.naturalWidth,
            height: currentTarget.naturalHeight,
          })
        }
        className={
          crop ? "absolute max-w-none" : "size-full object-cover object-top"
        }
        style={
          crop && size
            ? {
                width: (size.width / crop.width) * 100 + "%",
                left: (-crop.x / crop.width) * 100 + "%",
                top: (-crop.y / crop.height) * 100 + "%",
              }
            : undefined
        }
      />
      {crop && framed && (
        <PictureMarks
          marks={marks}
          crop={crop}
          width={width}
          activeId={activeId}
          thin={group}
        />
      )}
    </span>
  );
}

function Preview({
  selection,
  running,
  ...props
}: LayerProps & Pick<PictureProps, "selection" | "running">) {
  const image = useScreenshotImage(selection, running);
  return <PictureLayer {...props} image={image} />;
}

export function ActionPicture({
  selection,
  running,
  label,
  ratio = 16 / 9,
  height,
  formBoxes,
  cropPage,
  address,
  hostOnly,
  actions = [],
  framed = true,
  activeId,
  preload,
  heading,
  openAction,
  fallback,
}: PictureProps) {
  const { ref, visible } = useVisibleOnce<HTMLDivElement>("0px");
  const load = visible || preload;
  const image = useScreenshotImage(load ? selection : null, running);
  const { screenshot, src, imageFailed, isLoading } = image;
  const [wholePage, setWholePage] = useState<Size>();
  const [button, width] = usePictureWidth();
  const [wholePageButton, wholePageWidth] = usePictureWidth();
  // The last picture stays underneath until the new one has covered it.
  const [layers, setLayers] = useState<(string | undefined)[]>([]);
  const [shown] = layers;
  const onReady = useCallback(
    (id: string | undefined) => setLayers(([last]) => (id ? [id, last] : [])),
    [],
  );
  const dialog = useRef<HTMLDialogElement>(null);

  if (
    load &&
    !isLoading &&
    (!screenshot || !src || screenshot.archived || imageFailed)
  )
    return (
      fallback ??
      (address ? (
        <Address address={address} hostOnly={hostOnly} />
      ) : (
        <p className="text-sm text-muted-foreground">Screenshot unavailable.</p>
      ))
    );

  const group =
    preload && selection.kind === "action"
      ? groupPreviews(actions, selection.artifactId, activeId, layers)
      : null;
  const blockId = selection.kind === "action" && selection.workflowRunBlockId;
  return (
    <div ref={ref} className="min-w-0 shrink-0">
      {heading && (
        <h3 className="mb-2 text-sm text-muted-foreground">{heading}</h3>
      )}
      <div className="overflow-hidden rounded-lg border border-border">
        <Address address={address ?? null} hostOnly={hostOnly} bar />
        <button
          type="button"
          ref={button}
          className={cn(
            "relative isolate block w-full overflow-hidden focus-visible:outline-none focus-visible:after:absolute focus-visible:after:inset-0 focus-visible:after:z-20 focus-visible:after:border-2 focus-visible:after:border-ring",
            !openAction && "cursor-zoom-in",
          )}
          style={{
            aspectRatio: ratio,
            height: formBoxes && height,
            maxHeight: height,
          }}
          disabled={!openAction && !shown}
          onMouseDown={(event) => {
            // Keep the focused row selected until its picture receives the click.
            if (openAction && activeId) event.preventDefault();
          }}
          onClick={
            openAction ??
            (() => {
              if (!dialog.current) return;
              dialog.current.showModal();
              dialog.current.scrollTop = 0;
            })
          }
          aria-label={label}
        >
          {!shown && (
            <Skeleton className="absolute inset-0 rounded-none motion-reduce:animate-none" />
          )}
          <PictureLayer
            key={height ? src : undefined}
            image={image}
            actions={actions}
            framed={framed}
            activeId={group?.requested ? null : activeId}
            group={Boolean(openAction)}
            width={width}
            height={height}
            formBoxes={formBoxes}
            cropPage={cropPage}
            ratio={
              height ? Math.max(width / height, formBoxes ? 0 : ratio) : ratio
            }
            layerId="main"
            requested={!group?.requested || !shown}
            shown={shown === "main"}
            onReady={onReady}
          />
          {blockId &&
            group &&
            Array.from(group.previews, ([key, action]) => (
              <Preview
                key={key}
                layerId={key}
                selection={actionShot(action, blockId, !!action.target_box)}
                running={running}
                actions={[action]}
                group
                width={width}
                ratio={ratio}
                requested={key === group.requested}
                shown={shown === key}
                onReady={onReady}
              />
            ))}
        </button>
      </div>
      {!openAction && src && shown && (
        <dialog
          ref={dialog}
          aria-label="Whole page"
          className="m-auto max-h-screen w-screen max-w-full overflow-y-auto bg-transparent p-0 backdrop:bg-black/80"
        >
          <button
            type="button"
            ref={wholePageButton}
            aria-label="Close whole page"
            onClick={() => dialog.current?.close()}
            className="relative block w-full cursor-zoom-out overflow-hidden focus-visible:outline focus-visible:-outline-offset-2 focus-visible:outline-ring"
          >
            <img
              src={src}
              alt="Whole page"
              className="w-full"
              onLoad={({ currentTarget }) =>
                setWholePage({
                  width: currentTarget.naturalWidth,
                  height: currentTarget.naturalHeight,
                })
              }
            />
            {wholePage && screenshot && framed && (
              <PictureMarks
                marks={marksOn(actions, screenshot.artifact_id, wholePage)}
                crop={{ x: 0, y: 0, ...wholePage }}
                width={wholePageWidth}
              />
            )}
          </button>
        </dialog>
      )}
    </div>
  );
}
