import * as React from "react";

import { Button, type ButtonProps } from "@/components/ui/button";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { cn } from "@/util/utils";

type Props = Omit<ButtonProps, "size" | "variant"> & {
  label: string;
};

// The one style for per-row action icons; matches RowActionsKebab.
const RowIconButton = React.forwardRef<HTMLButtonElement, Props>(
  ({ label, className, ...props }, ref) => (
    <TooltipProvider>
      <Tooltip>
        <TooltipTrigger asChild>
          <Button
            ref={ref}
            size="icon"
            variant="ghost"
            aria-label={label}
            className={cn(
              "text-muted-foreground hover:text-foreground",
              className,
            )}
            {...props}
          />
        </TooltipTrigger>
        <TooltipContent>{label}</TooltipContent>
      </Tooltip>
    </TooltipProvider>
  ),
);
RowIconButton.displayName = "RowIconButton";

export { RowIconButton };
