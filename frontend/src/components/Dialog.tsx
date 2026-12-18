import type { ReactNode } from "react";
import { Button, Card } from "./ui";

// D-602: shared modal dialog helper - the design of SongDetailDialog (Card, close X top
// right, backdrop bg-black/60, z-50). Variable sizing via size:
//   "auto"            centered card, width from className (e.g. w-80 / w-96), wrapper p-4
//   "content"         as wide as the page content (max-w-5xl)
//   "maximized"       fills the wrapper on all viewports (still max-w-5xl)
//   "maximizedMobile" mobile (< md) fullscreen like D-577, desktop centered max-w-5xl
// forced: click outside does NOT close (alert-like confirm behavior); otherwise a click
// on the backdrop closes the dialog.
export function Dialog({
  testId,
  onClose,
  size = "auto",
  forced = false,
  closeTestId,
  className = "",
  children,
}: {
  testId: string;
  onClose: () => void;
  size?: "auto" | "content" | "maximized" | "maximizedMobile";
  forced?: boolean;
  closeTestId?: string;
  className?: string;
  children: ReactNode;
}) {
  const wrapperPad = size === "maximizedMobile" ? " md:p-4" : " p-4";
  const cardSize =
    size === "auto"
      ? ""
      : size === "content"
        ? "w-full max-w-5xl"
        : size === "maximized"
          ? "h-full w-full max-w-5xl"
          : "h-full w-full max-w-none rounded-none md:h-auto md:max-w-5xl md:rounded-lg";
  return (
    <div
      className={`fixed inset-0 z-50 flex items-center justify-center bg-black/60${wrapperPad}`}
      data-testid={testId}
      onClick={forced ? undefined : onClose}
    >
      <Card className={`relative overflow-y-auto ${cardSize} ${className}`}>
        <div onClick={(e) => e.stopPropagation()}>
          {closeTestId && (
            <button
              type="button"
              onClick={onClose}
              data-testid={closeTestId}
              title="Schließen"
              aria-label="Schließen"
              className="absolute right-2 top-2 z-10 flex h-8 w-8 items-center justify-center rounded bg-neutral-800 text-sm text-neutral-200 hover:bg-neutral-700"
            >
              ✕
            </button>
          )}
          {children}
        </div>
      </Card>
    </div>
  );
}

// D-602: forced confirm dialog over the shared helper (replaces window.confirm) - a click
// on the backdrop never closes it; only the explicit buttons do. key scopes the testids.
export function ConfirmDialog({
  dialogKey,
  message,
  confirmLabel = "Bestätigen",
  cancelLabel = "Abbrechen",
  onConfirm,
  onCancel,
}: {
  dialogKey: string;
  message: string;
  confirmLabel?: string;
  cancelLabel?: string;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  return (
    <Dialog
      testId={`confirm-${dialogKey}`}
      onClose={onCancel}
      forced
      className="w-96 space-y-3"
      closeTestId={`confirm-${dialogKey}-close`}
    >
      <div className="text-sm" data-testid={`confirm-${dialogKey}-message`}>{message}</div>
      <div className="flex justify-end gap-2">
        <Button variant="dangerSoft" onClick={onConfirm} testId={`confirm-${dialogKey}-confirm`}>
          {confirmLabel}
        </Button>
        <Button variant="ghost" onClick={onCancel} testId={`confirm-${dialogKey}-cancel`}>
          {cancelLabel}
        </Button>
      </div>
    </Dialog>
  );
}
