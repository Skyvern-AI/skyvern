import { ChevronDownIcon } from "@radix-ui/react-icons";
import {
  createContext,
  useContext,
  useEffect,
  useId,
  useRef,
  useState,
  type FocusEvent,
  type HTMLAttributes,
  type ReactNode,
} from "react";
import { Link } from "react-router-dom";

import { Button, type ButtonProps } from "@/components/ui/button";
import { cn } from "@/util/utils";

import { AppliedCheck } from "./cardChrome";
import { ICON_COLUMN } from "./cardLayout";
import { skipHeldPress } from "./heldPress";

// A way to start the agent has one body and stands in one of three places: a row of the card that shows all ways
// alike, a line that opens in place, or the main button of the way that the person named. Say, Marked, Act, Rest and
// Explains take the look of their place.
const PlaceContext = createContext<
  Readonly<{ place: "row" | "line" | "main"; icon: ReactNode }>
>({ place: "row", icon: null });

type Children = Readonly<{ children: ReactNode }>;

const PRESS_GROWTH_MS = 2000;
const FORM = "[data-form]";
const FIELD = ":is(input, textarea, button, [tabindex]):not(:disabled)";
export const FOCUS_RING =
  "rounded-sm focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";

function wordsOf(way: HTMLElement) {
  if (way.querySelector(FORM)) return "";
  return Array.from(
    way.querySelectorAll("[data-said]"),
    (words) => words.textContent,
  ).join(" ");
}

function whatCame(
  way: HTMLElement,
  form: HTMLElement | null,
  wordsLeft: boolean,
) {
  const field = form?.matches(FIELD)
    ? form
    : form?.querySelector<HTMLElement>(FIELD);
  const act = way.querySelector<HTMLElement>("[data-act]:not(:disabled)");
  const words =
    way.querySelector("[data-said]")?.closest<HTMLElement>("[role=group]") ??
    way.querySelector<HTMLElement>("[role=alert][tabindex]");
  const came = wordsLeft ? (words ?? act) : (field ?? act ?? words);
  if (came || !way.querySelector("[role=alert]")) return came;
  return way.querySelector<HTMLElement>("a[href]");
}

function useWay<T extends HTMLElement>(started: boolean) {
  const ref = useRef<T>(null);
  const pressedAt = useRef(0);
  const pressed = useRef(false);
  const held = useRef<Element | null>(null);
  const ours = useRef(false);
  // What was started before this mount goes on here, so its progress is read out too.
  const startedBefore = useRef(started);
  const [heard, setHeard] = useState("");

  useEffect(() => {
    const frame = ref.current;
    if (!frame) return;
    let words = wordsOf(frame);
    let form = frame.querySelector<HTMLElement>(FORM);
    const observer = new MutationObserver(() => {
      const open = frame.querySelector<HTMLElement>(FORM);
      const opened = open === form ? null : open;
      form = open;
      const left = held.current;
      const active = document.activeElement;
      let target: HTMLElement | null = null;
      if (left && !left.isConnected && (!active || active === document.body)) {
        // A new group's progress can arrive after its start button disappears.
        target = whatCame(frame, opened, left.matches("[role=group]"));
        target?.focus({ preventScroll: true });
      }
      const now = wordsOf(frame);
      if (now === words) return;
      const first = !words;
      words = now;
      if (pressed.current || (startedBefore.current && !first)) {
        setHeard(target?.matches("[role=group]") ? "" : now);
      }
    });
    const elsewhere = () => {
      if (!ours.current) held.current = null;
      ours.current = false;
    };
    observer.observe(frame, {
      childList: true,
      characterData: true,
      subtree: true,
    });
    document.addEventListener("focusin", elsewhere);
    return () => {
      observer.disconnect();
      document.removeEventListener("focusin", elsewhere);
    };
  }, []);

  // The card often ends the chat. Only a recent press should move the view.
  useEffect(() => {
    const element = ref.current;
    if (!element || typeof ResizeObserver === "undefined") return;
    let height = element.offsetHeight;
    const observer = new ResizeObserver(() => {
      const previous = height;
      height = element.offsetHeight;
      if (
        height > previous &&
        Date.now() - pressedAt.current < PRESS_GROWTH_MS
      ) {
        element.scrollIntoView({ block: "nearest" });
      }
    });
    const forgetPress = () => {
      pressedAt.current = 0;
    };
    observer.observe(element);
    window.addEventListener("wheel", forgetPress, { passive: true });
    window.addEventListener("touchmove", forgetPress, { passive: true });
    return () => {
      observer.disconnect();
      window.removeEventListener("wheel", forgetPress);
      window.removeEventListener("touchmove", forgetPress);
    };
  }, []);
  return {
    container: {
      ref,
      onClick: () => {
        pressed.current = true;
        pressedAt.current = Date.now();
      },
      // React reports focus in portaled menus too. Keep their trigger.
      onFocus: ({ target }: FocusEvent<T>) => {
        ours.current = true;
        if (ref.current?.contains(target)) held.current = target;
      },
    },
    region: (
      <span role="status" className="ph-no-capture sr-only" data-private>
        {heard}
      </span>
    ),
  };
}

export function Words({
  children,
  className,
  ...props
}: HTMLAttributes<HTMLParagraphElement>) {
  return (
    <p
      className={cn("break-words text-sm leading-5 text-foreground", className)}
      {...props}
    >
      {children}
    </p>
  );
}

// Grey words that belong to the line above them.
export function Aside({ children }: Children) {
  return (
    <Words className="text-pretty text-muted-foreground">{children}</Words>
  );
}

export function Note({ children, role }: Children & { role?: "alert" }) {
  return (
    <p
      role={role}
      className="break-words text-xs leading-4 text-muted-foreground max-md:text-[13px]"
    >
      {children}
    </p>
  );
}

export function Buttons(props: HTMLAttributes<HTMLDivElement>) {
  return <div className="flex flex-wrap items-center gap-2" {...props} />;
}

// A button can take the place of the one that was just pressed. A press of Enter or space that is still held down, or
// the second click of a double click, was not meant for it and does nothing.
function onNewPress(
  onClick: ButtonProps["onClick"],
): Pick<ButtonProps, "onKeyDown" | "onClick"> {
  return {
    onKeyDown: skipHeldPress,
    onClick: (event) => {
      if (event.detail > 1) event.preventDefault();
      else onClick?.(event);
    },
  };
}

export function Press({ className, onClick, ...props }: ButtonProps) {
  return (
    <Button
      type={props.asChild ? undefined : "button"}
      size="sm"
      className={cn("max-md:h-10 max-md:text-[13px]", className)}
      {...onNewPress(onClick)}
      {...props}
    />
  );
}

const INLINE_LINK =
  "inline-block underline underline-offset-2 hover:text-foreground max-md:-my-2.5 max-md:py-2.5";

export function InlineLink({
  to,
  newTab,
  children,
}: Children & Readonly<{ to: string; newTab?: boolean }>) {
  return (
    <Link
      to={to}
      className={INLINE_LINK}
      {...(newTab ? { target: "_blank", rel: "noreferrer" } : null)}
    >
      {children}
      {newTab ? <span className="sr-only"> (opens in new tab)</span> : null}
    </Link>
  );
}

// Corrects what the sentence before it says: in the card, or on the page that `to` names.
export function Change({
  label = "Change",
  ...props
}: ({ onClick: () => void; busy?: boolean } | { to: string }) & {
  label?: string;
}) {
  return (
    <span className="text-muted-foreground">
      {"to" in props ? (
        <InlineLink to={props.to}>{label}</InlineLink>
      ) : (
        <button
          type="button"
          aria-disabled={props.busy}
          className={cn(
            INLINE_LINK,
            "aria-disabled:pointer-events-none aria-disabled:opacity-50",
          )}
          {...onNewPress(props.busy ? undefined : props.onClick)}
        >
          {label}
        </button>
      )}
    </span>
  );
}

export function IconLine({ icon, children }: Children & { icon: ReactNode }) {
  return (
    <div className="flex min-w-0 gap-2.5">
      <span className={cn(ICON_COLUMN, "h-5 items-center")}>{icon}</span>
      <div className="flex min-w-0 flex-1 flex-col gap-2.5">{children}</div>
    </div>
  );
}

// The logins or lines of a list, a row each.
export function Rows({
  children,
  className,
}: Children & { className?: string }) {
  return (
    <ul
      className={cn(
        "ph-no-capture max-h-72 divide-y divide-border/55 overflow-y-auto rounded-md border",
        className,
      )}
      data-private
    >
      {children}
    </ul>
  );
}

// What only an opened line has room for.
export function OnlyInLine({ children }: Children) {
  const { place } = useContext(PlaceContext);
  return place === "line" ? <>{children}</> : null;
}

// What an opened line is about. The other places say it in their title or their button.
export function Explains({ children }: Children) {
  return (
    <OnlyInLine>
      <Aside>{children}</Aside>
    </OnlyInLine>
  );
}

// The main place has no title, so the way's icon stands beside what the way will do.
export function BesideIcon({ children }: Children) {
  const { place, icon } = useContext(PlaceContext);
  if (place !== "main") return <>{children}</>;
  return <IconLine icon={icon}>{children}</IconLine>;
}

type StatementProps = {
  children?: ReactNode;
  change?: ReactNode;
  note?: ReactNode;
};

export function Statement({ children, change, note }: StatementProps) {
  const sentenceId = useId();
  const noteId = useId();
  const labels = [children && sentenceId, note && noteId].filter(Boolean);
  return (
    <div
      role="group"
      tabIndex={-1}
      aria-labelledby={labels.join(" ")}
      className={cn("flex min-w-0 flex-col gap-1", FOCUS_RING)}
    >
      {children ? (
        <Words>
          <span id={sentenceId} data-said>
            {children}
          </span>
          {change ? <> {change}</> : null}
        </Words>
      ) : null}
      {note ? (
        <Aside>
          <span id={noteId} data-said>
            {note}
          </span>
        </Aside>
      ) : null}
    </div>
  );
}

export function Say(props: StatementProps) {
  return (
    <BesideIcon>
      <Statement {...props} />
    </BesideIcon>
  );
}

// Something with a mark of its own in the icon column.
export function Marked({ icon, children }: Children & { icon: ReactNode }) {
  const { place } = useContext(PlaceContext);
  if (place === "main") return <IconLine icon={icon}>{children}</IconLine>;
  return (
    <div className="relative min-w-0">
      <span
        className={cn(
          ICON_COLUMN,
          "absolute -left-[28px] top-0 h-5 items-center",
        )}
      >
        {icon}
      </span>
      {children}
    </div>
  );
}

export function Checked({ children }: Children) {
  return <Marked icon={<AppliedCheck />}>{children}</Marked>;
}

// The one button that finishes the way, or opens it in the main place.
export function Act({
  busy,
  className,
  onClick,
  ...props
}: ButtonProps & { busy?: boolean }) {
  const { place } = useContext(PlaceContext);
  const main = place === "main";
  const button = (
    <Press
      data-act
      size={main ? "default" : "sm"}
      aria-disabled={busy}
      onClick={busy ? undefined : onClick}
      className={cn(
        main &&
          "h-auto min-h-9 w-full whitespace-normal text-balance max-md:h-auto max-md:min-h-11",
        "aria-disabled:pointer-events-none aria-disabled:opacity-50",
        className,
      )}
      {...props}
    />
  );
  return main ? button : <Buttons>{button}</Buttons>;
}

// Everything else of a way.
export function Rest({ children }: Children) {
  const { place } = useContext(PlaceContext);
  if (place !== "main") return <>{children}</>;
  return <div className="flex min-w-0 flex-col gap-2.5 pl-7">{children}</div>;
}

export function WayRow({
  icon,
  title,
  started,
  children,
}: Children & { icon: ReactNode; title: string; started: boolean }) {
  const { container, region } = useWay<HTMLDivElement>(started);
  return (
    <PlaceContext.Provider value={{ place: "row", icon }}>
      <div className="px-3 py-3" {...container}>
        <IconLine icon={icon}>
          <Words className="text-balance font-medium">{title}</Words>
          {children}
        </IconLine>
        {region}
      </div>
    </PlaceContext.Provider>
  );
}

export function WayLine({
  icon,
  label,
  started,
  children,
}: Children & { icon: ReactNode; label: string; started: boolean }) {
  const bodyId = useId();
  const { container, region } = useWay<HTMLLIElement>(started);
  const [open, setOpen] = useState(started);
  // Closing keeps what the person already picked or typed.
  const [opened, setOpened] = useState(started);
  return (
    <PlaceContext.Provider value={{ place: "line", icon }}>
      <li {...container}>
        <button
          type="button"
          aria-expanded={open}
          aria-controls={bodyId}
          onClick={() => {
            setOpen(!open);
            setOpened(true);
          }}
          className="flex h-9 w-full min-w-0 items-center gap-2.5 px-3 text-left text-sm text-foreground hover:bg-slate-elevation3 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring max-md:h-11"
        >
          <span className={cn(ICON_COLUMN, "items-center")}>{icon}</span>
          <span className="min-w-0 flex-1 truncate">{label}</span>
          <ChevronDownIcon
            aria-hidden
            className={cn(
              "size-4 shrink-0 text-muted-foreground",
              open && "rotate-180",
            )}
          />
        </button>
        <div id={bodyId} hidden={!open}>
          {opened ? (
            <div className="flex flex-col gap-2.5 pb-3 pl-10 pr-3">
              {children}
            </div>
          ) : null}
        </div>
        {region}
      </li>
    </PlaceContext.Provider>
  );
}

export function WayMain({
  icon,
  started,
  children,
}: Children & { icon: ReactNode; started: boolean }) {
  const { container, region } = useWay<HTMLDivElement>(started);
  return (
    <PlaceContext.Provider value={{ place: "main", icon }}>
      <div className="flex min-w-0 flex-col gap-2.5" {...container}>
        {children}
        {region}
      </div>
    </PlaceContext.Provider>
  );
}
