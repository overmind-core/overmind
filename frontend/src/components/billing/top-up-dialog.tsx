import { type ReactElement, useState } from "react";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { Icon } from "@/components/ui/icons";
import { CreditTopUp } from "./credit-top-up";

/** Whole dollars only: the Stripe line item is one credit at $0.01, quantity = credit count. */
export function TopUpDialog({
  trigger,
  open: openProp,
  onOpenChange,
}: {
  trigger?: ReactElement;
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
}) {
  const [selfOpen, setSelfOpen] = useState(false);
  const open = openProp ?? selfOpen;
  const setOpen = (next: boolean) => {
    if (openProp === undefined) setSelfOpen(next);
    onOpenChange?.(next);
  };

  return (
    <Dialog onOpenChange={setOpen} open={open}>
      {openProp === undefined && (
        <DialogTrigger asChild>
          {trigger ?? (
            <Button size="sm" variant="secondary">
              <Icon.add />
              Add credits
            </Button>
          )}
        </DialogTrigger>
      )}

      <DialogContent size="md">
        <DialogHeader>
          <DialogTitle>Add credits</DialogTitle>
          <DialogDescription>
            Credits pay for training runs, inference, and workshop analysis. They never expire.
          </DialogDescription>
        </DialogHeader>

        <DialogBody>
          <CreditTopUp />
        </DialogBody>
      </DialogContent>
    </Dialog>
  );
}
