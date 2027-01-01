import {
  useEffect,
  useRef,
  useState,
  type ReactNode,
  type RefObject,
} from "react";
import {
  ArrowLeftIcon,
  ArrowRightIcon,
  GlobeIcon,
  ReloadIcon,
} from "@radix-ui/react-icons";
import { ZoomableImage } from "@/components/ZoomableImage";
import { Input } from "@/components/ui/input";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { cn } from "@/util/utils";
import { STREAM_CONTAINER_CLASS } from "./pasteFeedback";
import {
  InputOutageNotice,
  PastedNotice,
  StreamControlBar,
  TakeControlButton,
} from "./StreamControlBar";
import { SelectPopupList } from "./SelectPopupList";
import type { HistoryAction, InputOutage, SelectPopup } from "./useCdpInput";

interface InteractiveStreamViewProps {
  streamImgSrc: string;
  streamFormat: string;
  interactive: boolean;
  userIsControlling: boolean;
  setUserIsControlling: (v: boolean) => void;
  inputReady: boolean;
  inputOutage?: InputOutage | null;
  containerRef: RefObject<HTMLDivElement>;
  showControlButtons: boolean;
  handlers: {
    handleMouseDown: (e: React.MouseEvent<HTMLImageElement>) => void;
    handleMouseUp: (e: React.MouseEvent<HTMLImageElement>) => void;
    handleMouseMove: (e: React.MouseEvent<HTMLImageElement>) => void;
    handleKeyDown: (e: React.KeyboardEvent) => void;
    handleKeyUp: (e: React.KeyboardEvent) => void;
    handlePaste: (e: React.ClipboardEvent) => void;
  };
  currentUrl?: string;
  // The hint in the URL bar. With it, the bar stays in view while there is no URL.
  urlPlaceholder?: string;
  // A click on the picture puts the cursor into the URL bar. The bar takes it by itself only in
  // a page that has the focus: an embed must not take it from the page around it.
  focusUrl?: boolean;
  centered?: boolean;
  // Only wired up by callers that want the URL bar to double as a navigation
  // input (currently: the hosted-browser-session live view). Omitted, the bar
  // stays the plain read-only display every other caller already gets.
  onNavigate?: (url: string) => void;
  navigateError?: string | null;
  // True while a navigation the user started is loading: the chrome shows its loading sign.
  isNavigating?: boolean;
  // Wired alongside onNavigate by the live view: drives the chrome's back/forward/
  // reload controls. Omitted, the chrome renders as a URL bar with no nav buttons.
  onHistoryNavigate?: (action: HistoryAction) => void;
  // Passing this hands the frame to the caller: it receives the measured preview
  // width and is expected to draw the window (border, rounding, width) around us,
  // so we render flush instead. Omitted, we keep framing ourselves.
  onFrameWidthChange?: (width: number | null) => void;
  frameToken?: number;
  onFrameLoad?: (token: number) => void;
  // Omitted when the stream can't paste; the control bar then hides its paste controls.
  onPasteClipboard?: () => void;
  // Set briefly after each paste is sent; null hides the confirmation.
  pastedCharacters?: number | null;
  selectPopup?: SelectPopup | null;
  // Shown under the editable URL bar. Its wrapper takes no clicks, so only the hint's own card does.
  urlHint?: ReactNode;
  // Drawn over the picture by the caller, which owns its own pointer and keyboard handling.
  overlay?: ReactNode;
}

function UrlBar({
  url,
  disabled,
  className,
}: {
  url: string;
  disabled?: boolean;
  className?: string;
}) {
  return (
    <div
      className={cn(
        // px-2 matches NavigableUrlBar's form padding so the icon doesn't jump
        // sideways when the bar swaps between the two on take/release control.
        "flex h-8 w-full items-center gap-2 rounded-t-md bg-slate-800 px-2 text-xs text-slate-300",
        disabled && "cursor-not-allowed opacity-50",
        className,
      )}
      title={disabled ? "Take control to edit the URL" : undefined}
    >
      <GlobeIcon className="h-3 w-3 flex-shrink-0 text-slate-400" />
      <span className="truncate">{url}</span>
    </div>
  );
}

function NavButton({
  label,
  icon,
  disabled,
  onClick,
}: {
  label: string;
  icon: React.ReactNode;
  disabled: boolean;
  onClick: () => void;
}) {
  return (
    <Tooltip>
      {/* A disabled button emits no pointer events, so the trigger has to be the
          wrapper for the take-control hint to be reachable at all. */}
      <TooltipTrigger asChild>
        <span className="flex">
          <button
            type="button"
            aria-label={label}
            disabled={disabled}
            onClick={onClick}
            className={cn(
              "flex h-7 w-7 flex-shrink-0 items-center justify-center rounded-full text-slate-300",
              "focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-slate-500",
              disabled
                ? "cursor-not-allowed opacity-50"
                : "hover:bg-slate-700 hover:text-foreground",
            )}
          >
            {icon}
          </button>
        </span>
      </TooltipTrigger>
      <TooltipContent>
        {disabled ? "Take control to navigate" : label}
      </TooltipContent>
    </Tooltip>
  );
}

function NavigableUrlBar({
  url,
  placeholder = "Enter a URL and press Enter",
  inputRef,
  focused,
  onNavigate,
  navigateError,
  isNavigating,
  className,
}: {
  url: string;
  placeholder?: string;
  inputRef: RefObject<HTMLInputElement>;
  focused?: boolean;
  onNavigate: (url: string) => void;
  navigateError?: string | null;
  isNavigating?: boolean;
  className?: string;
}) {
  const [value, setValue] = useState(url);
  const isFocusedRef = useRef(false);

  useEffect(() => {
    // Don't stomp a URL the user is mid-typing if the remote page navigates elsewhere
    // (e.g. an in-flight action) while they still have the input focused.
    if (!isFocusedRef.current) {
      setValue(url);
    }
  }, [url]);

  useEffect(() => {
    if (
      focused &&
      document.hasFocus() &&
      document.activeElement === document.body
    ) {
      inputRef.current?.focus({ preventScroll: true });
    }
  }, [focused, inputRef]);

  return (
    <form
      className={cn(
        "flex h-8 w-full items-center gap-2 rounded-t-md bg-slate-800 px-2",
        className,
        navigateError &&
          "max-md:h-auto max-md:flex-wrap max-md:gap-y-0 max-md:rounded-2xl max-md:py-0.5",
      )}
      onSubmit={(e) => {
        e.preventDefault();
        const trimmed = value.trim();
        if (trimmed) {
          onNavigate(trimmed);
        }
      }}
    >
      {isNavigating ? (
        // The globe's own box, so the address does not move when the two swap.
        <span
          data-testid="url-loading-spinner"
          aria-hidden="true"
          className="h-3 w-3 flex-shrink-0 rounded-full border-2 border-slate-600 border-t-sky-400 motion-safe:animate-spin"
        />
      ) : (
        <GlobeIcon className="h-3 w-3 flex-shrink-0 text-slate-400" />
      )}
      <Input
        ref={inputRef}
        value={value}
        onChange={(e) => setValue(e.target.value)}
        onFocus={() => {
          isFocusedRef.current = true;
        }}
        onBlur={() => {
          isFocusedRef.current = false;
        }}
        onClick={(e) => e.stopPropagation()}
        // The stream container forwards every keystroke to the remote CDP session
        // (see InteractiveStreamView's onKeyDown/onKeyUp); typing a URL must not
        // also leak as keyboard input to the page being viewed.
        onKeyDown={(e) => e.stopPropagation()}
        onKeyUp={(e) => e.stopPropagation()}
        placeholder={placeholder}
        className="h-6 flex-1 border-none bg-transparent px-1 text-xs text-slate-100 shadow-none focus-visible:ring-1 focus-visible:ring-slate-500"
      />
      {navigateError && (
        <span
          role="status"
          title={navigateError}
          className="min-w-0 max-w-[70%] truncate text-xs text-red-400 max-md:max-w-none max-md:basis-full max-md:whitespace-normal max-md:pb-1 max-md:text-[13px] max-md:[overflow-wrap:anywhere]"
        >
          {navigateError}
        </span>
      )}
    </form>
  );
}

// Swapping an img's src can paint one empty frame while the new picture loads, which
// flashes on every screencast frame. Each frame is decoded in the hidden back image and
// only then raised, and the previous frame stays painted underneath when it is the same shape.
function BufferedFrame({
  src,
  frameToken,
  onFrameLoad,
  onShape,
  rootRef,
  imgProps,
  className,
  style,
}: {
  src: string;
  frameToken?: number;
  onFrameLoad?: (token: number) => void;
  onShape?: (naturalWidth: number, naturalHeight: number) => void;
  rootRef?: RefObject<HTMLDivElement>;
  imgProps?: React.ImgHTMLAttributes<HTMLImageElement>;
  className?: string;
  style?: React.CSSProperties;
}) {
  const firstRef = useRef<HTMLImageElement>(null);
  const secondRef = useRef<HTMLImageElement>(null);
  const frontRef = useRef(0);
  const shownSrcRef = useRef<string | null>(null);
  const busyRef = useRef(false);
  const latestRef = useRef({ src, frameToken, onFrameLoad, onShape });
  latestRef.current = { src, frameToken, onFrameLoad, onShape };

  useEffect(() => {
    if (busyRef.current) {
      return;
    }
    busyRef.current = true;
    void (async () => {
      try {
        // Loops so a frame that arrived mid-decode is picked up without a second pump.
        while (latestRef.current.src !== shownSrcRef.current) {
          const next = latestRef.current;
          const front = (frontRef.current === 0 ? firstRef : secondRef).current;
          const back = (frontRef.current === 0 ? secondRef : firstRef).current;
          if (!front || !back) {
            return;
          }
          shownSrcRef.current = next.src;
          back.style.visibility = "hidden";
          back.src = next.src;
          try {
            await back.decode?.();
          } catch {
            continue;
          }
          back.dataset.frameToken = String(next.frameToken ?? 0);
          back.style.zIndex = "1";
          back.style.visibility = "visible";
          front.style.zIndex = "0";
          // A differently shaped old frame would show around the new one in the letterbox bars.
          if (
            front.naturalWidth * back.naturalHeight !==
            back.naturalWidth * front.naturalHeight
          ) {
            front.style.visibility = "hidden";
          }
          frontRef.current = 1 - frontRef.current;
          next.onShape?.(back.naturalWidth, back.naturalHeight);
          next.onFrameLoad?.(next.frameToken ?? 0);
        }
      } finally {
        busyRef.current = false;
      }
    })();
  }, [src]);

  return (
    <div
      ref={rootRef}
      className={cn("relative overflow-hidden", className)}
      style={style}
    >
      {[firstRef, secondRef].map((ref, index) => (
        <img
          {...imgProps}
          key={index}
          ref={ref}
          alt=""
          decoding="sync"
          className={cn(
            "absolute inset-0 h-full w-full object-contain",
            // Chrome outlines an image that has no picture yet; the spare buffer has none until a second frame comes.
            "[&:not([src])]:invisible",
          )}
        />
      ))}
    </div>
  );
}

function InteractiveStreamView({
  streamImgSrc,
  streamFormat,
  interactive,
  userIsControlling,
  setUserIsControlling,
  inputReady,
  inputOutage,
  containerRef,
  showControlButtons,
  handlers,
  currentUrl,
  urlPlaceholder,
  focusUrl,
  centered,
  onNavigate,
  navigateError,
  isNavigating,
  onHistoryNavigate,
  onFrameWidthChange,
  frameToken,
  onFrameLoad,
  onPasteClipboard,
  pastedCharacters,
  selectPopup,
  urlHint,
  overlay,
}: InteractiveStreamViewProps) {
  const imgDataUrl = `data:image/${streamFormat};base64,${streamImgSrc}`;
  const frameRef = useRef<HTMLDivElement>(null);
  const urlInputRef = useRef<HTMLInputElement>(null);
  // The window is sized to the letterboxed picture, so its width has to come from the
  // frame's height and the picture's intrinsic aspect ratio.
  //
  // We derive width from the observed *height* rather than reading contentRect.width
  // directly: previewWidth is fed back as the frame's own width, so measuring width here
  // would create a feedback loop that can only shrink, never grow back on a wider layout.
  // Height isn't constrained by that style, so it stays a trustworthy input.
  const [frameHeight, setFrameHeight] = useState<number | null>(null);
  const [aspectRatio, setAspectRatio] = useState<number | null>(null);
  const previewWidth =
    frameHeight && aspectRatio ? Math.round(frameHeight * aspectRatio) : null;
  // A fixed beat that acknowledges the click on the button itself; the chrome's loading
  // sign follows the real load, and a server that reports no load end shows only this.
  const [isReloading, setIsReloading] = useState(false);
  const parentOwnsFrame = Boolean(onFrameWidthChange);
  const onFrameWidthChangeRef = useRef(onFrameWidthChange);

  useEffect(() => {
    onFrameWidthChangeRef.current = onFrameWidthChange;
  }, [onFrameWidthChange]);

  useEffect(() => {
    const el = frameRef.current;
    if (!el) {
      return;
    }
    const observer = new ResizeObserver((entries) => {
      const height = entries[0]?.contentRect.height;
      if (height) {
        setFrameHeight(height);
      }
    });
    observer.observe(el);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    if (previewWidth) {
      onFrameWidthChangeRef.current?.(previewWidth);
    }
  }, [previewWidth]);

  // Leave the parent's frame full-width again rather than stuck at the width of a
  // preview that is no longer on screen.
  useEffect(() => () => onFrameWidthChangeRef.current?.(null), []);

  useEffect(() => {
    if (!isReloading) {
      return;
    }
    const timeout = setTimeout(() => setIsReloading(false), 900);
    return () => clearTimeout(timeout);
  }, [isReloading]);

  if (interactive) {
    const showNavigableBar =
      Boolean(onNavigate) && userIsControlling && currentUrl !== undefined;
    const readOnlyUrl = currentUrl || urlPlaceholder;
    const showReadOnlyBar = !showNavigableBar && Boolean(readOnlyUrl);
    const showUrlBar = showNavigableBar || showReadOnlyBar;

    // Inside the chrome the bar is a pill sitting in the toolbar row, so it drops the
    // full-width/top-rounding the standalone bar carries. px-3 stays matched across both
    // so the globe doesn't shift sideways on take/release control.
    const pillClassName = "h-7 flex-1 rounded-full bg-slate-900 px-3";

    const urlBar = showNavigableBar ? (
      <NavigableUrlBar
        url={currentUrl ?? ""}
        placeholder={urlPlaceholder}
        inputRef={urlInputRef}
        focused={focusUrl}
        onNavigate={onNavigate!}
        navigateError={navigateError}
        isNavigating={isNavigating}
        className={pillClassName}
      />
    ) : showReadOnlyBar ? (
      <UrlBar
        url={readOnlyUrl!}
        disabled={Boolean(onNavigate) && !userIsControlling}
        className={pillClassName}
      />
    ) : null;

    // Back/forward/reload always no-op safely at the ends of history (the server checks
    // the stack), so they stay enabled rather than needing a pushed can-go-back state.
    const navDisabled = !userIsControlling;
    const browserChrome = showUrlBar ? (
      <div className="relative flex w-full flex-shrink-0 items-center gap-1 bg-slate-800 px-2 py-1.5 max-md:items-start">
        {onHistoryNavigate && (
          <TooltipProvider delayDuration={200}>
            <NavButton
              label="Back"
              icon={<ArrowLeftIcon className="h-4 w-4" />}
              disabled={navDisabled}
              onClick={() => onHistoryNavigate("back")}
            />
            <NavButton
              label="Forward"
              icon={<ArrowRightIcon className="h-4 w-4" />}
              disabled={navDisabled}
              onClick={() => onHistoryNavigate("forward")}
            />
            <NavButton
              label="Reload"
              icon={
                <ReloadIcon
                  className={cn("h-3.5 w-3.5", isReloading && "animate-spin")}
                />
              }
              disabled={navDisabled}
              onClick={() => {
                setIsReloading(true);
                onHistoryNavigate("reload");
              }}
            />
          </TooltipProvider>
        )}
        {urlBar}
        {showNavigableBar && isNavigating && (
          <div
            role="progressbar"
            aria-label="Loading page"
            className="absolute inset-x-0 bottom-0 h-0.5 overflow-hidden"
          >
            <div className="h-full w-1/3 animate-stream-loading bg-sky-400 motion-reduce:w-full motion-reduce:animate-none" />
          </div>
        )}
      </div>
    ) : null;

    const imgInteractionProps = {
      onMouseDown: handlers.handleMouseDown,
      onMouseUp: handlers.handleMouseUp,
      onMouseMove: handlers.handleMouseMove,
      onClick: focusUrl ? () => urlInputRef.current?.focus() : undefined,
      onContextMenu: (e: React.MouseEvent) => e.preventDefault(),
      draggable: false,
    };

    const controlOverlays = (
      <>
        {showControlButtons && !userIsControlling && inputReady && (
          // The overlay covers the whole picture, so a click anywhere on it is
          // someone trying to use the page: take control instead of eating the
          // click (this layer alone drew ~470 dead clicks from a fifth of studio
          // users). The button stays the keyboard/screen-reader path.
          <div
            data-testid="take-control-overlay"
            className="absolute inset-0 z-10 flex cursor-pointer items-center justify-center"
            onClick={() => setUserIsControlling(true)}
          >
            <TakeControlButton onClick={() => setUserIsControlling(true)} />
          </div>
        )}
        <PastedNotice characters={pastedCharacters ?? null} />
        <InputOutageNotice outage={inputOutage ?? null} />
        {overlay}
        {selectPopup && userIsControlling && aspectRatio && (
          <SelectPopupList
            popup={selectPopup}
            frameRef={frameRef}
            aspectRatio={aspectRatio}
            containerRef={containerRef}
          />
        )}
        {showControlButtons && userIsControlling && (
          <StreamControlBar
            onStop={() => setUserIsControlling(false)}
            onPaste={
              onPasteClipboard &&
              (() => {
                onPasteClipboard();
                // Keystrokes after a paste belong to the page, not the button.
                containerRef.current?.focus();
              })
            }
          />
        )}
      </>
    );

    return (
      <div
        ref={containerRef}
        data-live-browser=""
        className={cn(
          "relative h-full w-full outline-none",
          STREAM_CONTAINER_CLASS,
        )}
        // A page without a website has nothing to type into, so the Tab key goes past it.
        tabIndex={focusUrl ? -1 : 0}
        onKeyDown={handlers.handleKeyDown}
        onKeyUp={handlers.handleKeyUp}
        onPaste={handlers.handlePaste}
      >
        {/* Chrome and viewport share previewWidth so the window sizes to the letterboxed
            picture rather than the pane, the way a real browser window frames its page.
            When the parent owns the frame it applies that width (and the border) itself,
            around its own tab strip too, so here we just fill it.
            previewWidth comes from the height alone, so a pane taller than the picture's
            aspect ratio (the studio's browser pane) asks for more width than it has;
            max-w-full keeps the window inside it and letterboxes instead of cropping. */}
        <div
          className={cn(
            "mx-auto flex h-full w-full max-w-full flex-col items-center overflow-hidden",
            !parentOwnsFrame && "rounded-md shadow-elevated",
          )}
          style={
            !parentOwnsFrame && previewWidth
              ? { width: previewWidth }
              : undefined
          }
        >
          {browserChrome}
          {urlHint && showNavigableBar ? (
            <div className="relative z-10 h-0 w-full shrink-0">
              <div className="pointer-events-none absolute left-2 top-2 max-w-[min(20rem,calc(100%-1.5rem))]">
                {urlHint}
              </div>
            </div>
          ) : null}
          <BufferedFrame
            rootRef={frameRef}
            src={imgDataUrl}
            frameToken={frameToken}
            onFrameLoad={onFrameLoad}
            onShape={(naturalWidth, naturalHeight) => {
              if (naturalWidth && naturalHeight) {
                setAspectRatio(naturalWidth / naturalHeight);
              }
            }}
            imgProps={imgInteractionProps}
            // The stacked images are out of flow, so under an auto-height ancestor this
            // is what gives the frame a height; a flexed height overrides it.
            style={aspectRatio ? { aspectRatio } : undefined}
            className={cn(
              "min-h-0 w-full flex-1",
              !parentOwnsFrame && (showUrlBar ? "rounded-b-md" : "rounded-md"),
              { "cursor-default": userIsControlling },
            )}
          />
        </div>
        {controlOverlays}
      </div>
    );
  }

  // Plain img (not ZoomableImage) so h-full resolves here; ZoomableImage's bare
  // auto-height wrapper collapses the height and pins the frame to the top.
  if (centered) {
    return (
      <div className="flex h-full w-full flex-col">
        {currentUrl && <UrlBar url={currentUrl} />}
        <BufferedFrame
          src={imgDataUrl}
          frameToken={frameToken}
          onFrameLoad={onFrameLoad}
          className={cn(
            "min-h-0 w-full flex-1",
            currentUrl ? "rounded-b-md" : "rounded-md",
          )}
        />
      </div>
    );
  }

  return (
    <div className="h-full w-full">
      {currentUrl && <UrlBar url={currentUrl} />}
      <ZoomableImage
        src={imgDataUrl}
        className={
          currentUrl ? "h-[calc(100%-2rem)] rounded-b-md" : "rounded-md"
        }
      />
    </div>
  );
}

export { InteractiveStreamView };
