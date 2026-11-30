import { useState } from "react";

import { useClerk } from "@clerk/clerk-react";
import { Link } from "@tanstack/react-router";

import { HeaderCredits } from "@/components/header-credits";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Icon } from "@/components/ui/icons";
import { SidebarMenuButton, useSidebar } from "@/components/ui/sidebar";
import { config } from "@/config";
import { useAuthContext } from "@/contexts/auth-context";
import { useGuestGate } from "@/hooks/use-guest-gate";
import { useOnboardingStatus } from "@/hooks/use-query";
import { PUBLIC_PRICING_URL } from "@/lib/marketing";

function ClerkManageAccountItem() {
  const clerk = useClerk();
  return (
    <DropdownMenuItem onSelect={() => void clerk.openUserProfile()}>
      <Icon.user /> Manage account
    </DropdownMenuItem>
  );
}

export function AccountMenu({ onFeedback }: { onFeedback: () => void }) {
  const { user, signOut, isSignedIn } = useAuthContext();
  const { state, isMobile, setOpenMobile } = useSidebar();
  const { data: me } = useOnboardingStatus(isSignedIn);
  const guard = useGuestGate();
  const [open, setOpen] = useState(false);
  const name = user?.name || user?.email || "Help & settings";
  const label = user ? "Account and settings" : "Help and settings";
  const closeMobile = () => {
    if (isMobile) setOpenMobile(false);
  };

  return (
    <DropdownMenu onOpenChange={setOpen} open={open}>
      <DropdownMenuTrigger asChild>
        <SidebarMenuButton aria-label={label} className="text-muted-foreground" tooltip={label}>
          {user?.picture ? (
            <img
              alt=""
              className="aspect-square size-5 shrink-0 rounded-sm object-cover"
              height={20}
              referrerPolicy="no-referrer"
              src={user.picture}
              width={20}
            />
          ) : user ? (
            <Icon.user className="!size-[17px]" />
          ) : (
            <Icon.settings className="!size-[17px]" />
          )}
          <span className="min-w-0 flex-1 truncate text-xs group-data-[collapsible=icon]:hidden">
            {name}
          </span>
          <Icon.menu className="!size-3.5 group-data-[collapsible=icon]:hidden" />
        </SidebarMenuButton>
      </DropdownMenuTrigger>
      <DropdownMenuContent
        align="start"
        className="w-64 max-w-[calc(100vw-1rem)] motion-reduce:animate-none"
        side={state === "collapsed" && !isMobile ? "right" : "top"}
        sideOffset={8}
      >
        <DropdownMenuLabel className="px-2 pt-2 pb-1 font-normal">
          <p className="truncate text-sm font-medium">{name}</p>
          {user?.email && user.email !== name && (
            <p className="truncate text-xs text-muted-foreground">{user.email}</p>
          )}
          {isSignedIn && <HeaderCredits />}
        </DropdownMenuLabel>
        {isSignedIn && config.clerkReady && <ClerkManageAccountItem />}
        <DropdownMenuItem asChild>
          <Link
            onClick={guard(closeMobile)}
            search={(prev) => ({ projectId: prev.projectId })}
            to="/settings"
          >
            <Icon.settings />
            Settings & billing
          </Link>
        </DropdownMenuItem>
        {me?.billingEnabled && (
          <DropdownMenuItem asChild>
            <a href={PUBLIC_PRICING_URL} rel="noreferrer" target="_blank">
              <Icon.credits />
              View plans
              <span className="ml-auto text-xs text-muted-foreground">
                {me.plan === "pro" ? "Pro" : "Free"}
              </span>
            </a>
          </DropdownMenuItem>
        )}
        <DropdownMenuItem asChild>
          <Link
            onClick={guard(closeMobile)}
            search={(prev) => ({ projectId: prev.projectId })}
            to="/observability/integrations"
          >
            <Icon.integrations />
            Integrations
          </Link>
        </DropdownMenuItem>
        <div className="pt-2">
          <DropdownMenuItem asChild>
            <a href="https://docs.overmindlab.ai" rel="noreferrer" target="_blank">
              <Icon.docs />
              Documentation
            </a>
          </DropdownMenuItem>
          <DropdownMenuItem asChild>
            <a href="https://discord.gg/TPF722ZKuj" rel="noreferrer" target="_blank">
              <Icon.discord />
              Community
            </a>
          </DropdownMenuItem>
          <DropdownMenuItem
            onSelect={() => {
              closeMobile();
              onFeedback();
            }}
          >
            <Icon.megaphone />
            Send feedback
          </DropdownMenuItem>
        </div>
        {isSignedIn && (
          <div className="pt-2">
            <DropdownMenuItem
              onSelect={() => {
                void signOut().then(() => {
                  // Drop account-scoped caches and keep Back off protected pages.
                  window.location.replace("/login");
                });
              }}
            >
              <Icon.logout />
              Sign out
            </DropdownMenuItem>
          </div>
        )}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
