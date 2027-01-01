import { cn } from "@/util/utils";
import {
  forwardRef,
  type ComponentPropsWithoutRef,
  type ReactNode,
} from "react";

type Props = ComponentPropsWithoutRef<"textarea"> & {
  value: string;
  copy?: ReactNode;
};

export const GrowingField = forwardRef<HTMLTextAreaElement, Props>(
  function GrowingField(
    { value, copy, placeholder, className, ...props },
    ref,
  ) {
    return (
      <div className="grid min-w-0 grid-cols-1 supports-[-webkit-touch-callout:none]:-mx-[3px]">
        <div
          aria-hidden="true"
          className={cn(
            "pointer-events-none col-start-1 row-start-1 whitespace-pre-wrap [overflow-wrap:anywhere] supports-[-webkit-touch-callout:none]:px-[3px]",
            className,
            "text-transparent",
          )}
        >
          {copy ?? (value || placeholder || "\u200b")}
        </div>
        <textarea
          {...props}
          ref={ref}
          rows={1}
          value={value}
          placeholder={placeholder}
          className={cn(
            "col-start-1 row-start-1 h-full w-full min-w-0 resize-none overflow-hidden border-0 bg-transparent p-0 outline-none [overflow-wrap:anywhere] placeholder:text-muted-foreground focus-visible:ring-0 max-md:scroll-mb-36",
            className,
          )}
        />
      </div>
    );
  },
);
