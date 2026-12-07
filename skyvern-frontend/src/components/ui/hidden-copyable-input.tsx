import { useRef, useState } from "react";
import { Button } from "./button";
import { Input } from "./input";
import {
  CheckIcon,
  CopyIcon,
  Cross2Icon,
  EyeOpenIcon,
  EyeClosedIcon,
} from "@radix-ui/react-icons";
import { copyText } from "@/util/copyText";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";

type Props = {
  value: string;
};

function HiddenCopyableInput({ value }: Props) {
  const [hidden, setHidden] = useState(true);
  const [revealTooltipOpen, setRevealTooltipOpen] = useState(false);

  const [copied, setCopied] = useState<"ok" | "failed" | null>(null);
  const [copyTooltipOpen, setCopyTooltipOpen] = useState(false);

  const inputValue = hidden ? "**** **** **** ****" : value;

  const handleToggleHidden = () => {
    setRevealTooltipOpen(false);
    setHidden((prev) => !prev);
    setTimeout(() => setRevealTooltipOpen(true), 10);
  };

  const resetTimer = useRef<ReturnType<typeof setTimeout>>();

  const handleCopy = () => {
    // A pending reset from an earlier copy must not wipe the result of this one.
    clearTimeout(resetTimer.current);
    copyText(value)
      .catch(() => false)
      .then((ok) => {
        setCopied(ok ? "ok" : "failed");
        setCopyTooltipOpen(true);
        // A failed copy stays shown until the next click, so nobody leaves thinking the secret was copied.
        if (!ok) return;
        resetTimer.current = setTimeout(() => {
          setCopyTooltipOpen(false);
          resetTimer.current = setTimeout(() => setCopied(null), 200);
        }, 3000);
      });
  };

  return (
    <TooltipProvider delayDuration={200}>
      <div className="relative w-full">
        <Input value={inputValue} className="h-10 pr-[7rem]" readOnly />
        <div className="absolute inset-y-0 right-1 flex items-center gap-1">
          <Tooltip open={revealTooltipOpen} onOpenChange={setRevealTooltipOpen}>
            <TooltipTrigger asChild>
              <Button
                size="sm"
                variant="secondary"
                onClick={handleToggleHidden}
                onMouseEnter={() => setRevealTooltipOpen(true)}
                onMouseLeave={() => setRevealTooltipOpen(false)}
              >
                {hidden ? (
                  <EyeOpenIcon className="h-4 w-4" />
                ) : (
                  <EyeClosedIcon className="h-4 w-4" />
                )}
              </Button>
            </TooltipTrigger>
            <TooltipContent side="top">
              {hidden ? "Reveal" : "Hide"}
            </TooltipContent>
          </Tooltip>
          <Tooltip
            open={copyTooltipOpen}
            onOpenChange={(open) => {
              if (!copied) setCopyTooltipOpen(open);
            }}
          >
            <TooltipTrigger asChild>
              <Button size="sm" variant="secondary" onClick={handleCopy}>
                {copied === "ok" ? (
                  <CheckIcon className="h-4 w-4" />
                ) : copied === "failed" ? (
                  <Cross2Icon className="h-4 w-4" />
                ) : (
                  <CopyIcon className="h-4 w-4" />
                )}
              </Button>
            </TooltipTrigger>
            <TooltipContent side="top">
              {copied === "ok"
                ? "Copied!"
                : copied === "failed"
                  ? "Couldn't copy. Reveal it and copy it by hand."
                  : "Copy"}
            </TooltipContent>
          </Tooltip>
        </div>
      </div>
    </TooltipProvider>
  );
}

export { HiddenCopyableInput };
