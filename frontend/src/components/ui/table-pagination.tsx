import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Spinner } from "@/components/ui/spinner";
import { cn, paginationFromPageLimit } from "@/lib/utils";

interface TablePaginationProps {
  className?: string;
  /** Compact pagination for notebook cells. */
  size?: "default" | "xs";
  page: number;
  pageSize: number;
  count: number;
  loading?: boolean;
  onPageChange: (page: number) => void;
  onPageSizeChange: (size: number) => void;
}

export function TablePagination({
  className,
  size = "default",
  count,
  loading = false,
  page,
  pageSize,
  onPageChange,
  onPageSizeChange,
}: TablePaginationProps) {
  const pagination = paginationFromPageLimit({ count, page, pageSize });

  return (
    <nav
      aria-label="Table pagination"
      className={cn(
        "flex flex-wrap items-center justify-between gap-x-4 gap-y-2 text-xs text-muted-foreground",
        size === "xs" ? "px-2.5 py-1" : "px-3 py-3",
        className
      )}
    >
      <div
        aria-live="polite"
        className="flex flex-1 items-center gap-2 whitespace-nowrap tabular-nums"
      >
        {loading ? (
          <>
            <Spinner size="sm" />
            Loading page {page}
          </>
        ) : pagination.count > 0 ? (
          <>
            {pagination.startItem.toLocaleString()}–{pagination.endItem.toLocaleString()} of{" "}
            {pagination.total.toLocaleString()} {pagination.total === 1 ? "row" : "rows"}
          </>
        ) : (
          "0 rows"
        )}
      </div>
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2 sm:gap-x-6">
        <div className="flex items-center gap-2 whitespace-nowrap">
          <span>Rows per page</span>
          <Select onValueChange={(v) => onPageSizeChange(Number(v))} value={String(pageSize)}>
            {/* w-20, not 70px — three digits plus the chevron need the room. */}
            <SelectTrigger
              aria-label="Rows per page"
              className="w-20"
              size={size === "xs" ? "xs" : "sm"}
            >
              <SelectValue placeholder={pageSize} />
            </SelectTrigger>
            <SelectContent side="top">
              {[10, 25, 50, 100].map((size) => (
                <SelectItem key={size} value={String(size)}>
                  {size}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
        <div className="whitespace-nowrap tabular-nums">
          Page {page.toLocaleString()} of {pagination.totalPages.toLocaleString()}
        </div>
        <div className="flex items-center gap-2">
          <Button
            aria-label="Go to first page"
            className="hidden lg:inline-flex"
            disabled={loading || !pagination.hasPrevious}
            onClick={() => onPageChange(1)}
            size={size === "xs" ? "icon-xs" : "icon-sm"}
            variant="outline"
          >
            <span aria-hidden="true" className="flex -space-x-2">
              <Icon.chevronLeft className="size-4" />
              <Icon.chevronLeft className="size-4" />
            </span>
          </Button>
          <Button
            disabled={loading || !pagination.hasPrevious}
            onClick={() => onPageChange(page - 1)}
            size={size === "xs" ? "icon-xs" : "icon-sm"}
            variant="outline"
          >
            <span className="sr-only">Go to previous page</span>
            <Icon.chevronLeft />
          </Button>
          <Button
            disabled={loading || !pagination.hasNext}
            onClick={() => onPageChange(page + 1)}
            size={size === "xs" ? "icon-xs" : "icon-sm"}
            variant="outline"
          >
            <span className="sr-only">Go to next page</span>
            <Icon.chevronRight />
          </Button>
          <Button
            aria-label="Go to last page"
            className="hidden lg:inline-flex"
            disabled={loading || !pagination.hasNext}
            onClick={() => onPageChange(pagination.totalPages)}
            size={size === "xs" ? "icon-xs" : "icon-sm"}
            variant="outline"
          >
            <span aria-hidden="true" className="flex -space-x-2">
              <Icon.chevronRight className="size-4" />
              <Icon.chevronRight className="size-4" />
            </span>
          </Button>
        </div>
      </div>
    </nav>
  );
}
