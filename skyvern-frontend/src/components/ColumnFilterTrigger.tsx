import * as React from "react";

import { FunnelIcon } from "@/components/icons/FunnelIcon";
import { Button } from "@/components/ui/button";
import { cn } from "@/util/utils";

type Props = React.ComponentPropsWithoutRef<typeof Button> & {
  active: boolean;
};

// Funnel button that sits beside a table column label; pass it as a Radix asChild trigger.
const ColumnFilterTrigger = React.forwardRef<HTMLButtonElement, Props>(
  ({ active, className, ...props }, ref) => (
    <Button
      ref={ref}
      type="button"
      variant="ghost"
      size="icon"
      data-active={active ? "true" : undefined}
      className={cn(
        "h-6 w-6",
        active
          ? "text-foreground"
          : "text-muted-foreground hover:text-foreground",
        className,
      )}
      {...props}
    >
      <FunnelIcon className="h-3.5 w-3.5" filled={active} />
    </Button>
  ),
);
ColumnFilterTrigger.displayName = "ColumnFilterTrigger";

export { ColumnFilterTrigger };
