import type { ReactNode } from "react";

// E8: cards directly on the page background get a subtle 3D look (shadow-md
// shadow-black/40); cards nested inside another card stay flat (flat prop)
export function Card({ children, className = "", flat = false, testId }: { children: ReactNode; className?: string; flat?: boolean; testId?: string }) {
  return (
    <div data-testid={testId} className={`rounded-lg border border-neutral-800 bg-neutral-900 p-4 ${flat ? "" : "shadow-md shadow-black/40"} ${className}`}>{children}</div>
  );
}

export function Button({
  children,
  onClick,
  disabled,
  variant = "primary",
  type = "button",
  testId,
  title,
  className = "",
}: {
  children: ReactNode;
  onClick?: () => void;
  disabled?: boolean;
  variant?: "primary" | "danger" | "ghost" | "dangerSoft";
  type?: "button" | "submit";
  testId?: string;
  title?: string;
  className?: string;
}) {
  const styles = {
    primary: "bg-emerald-600 hover:bg-emerald-500 text-white",
    danger: "bg-red-700 hover:bg-red-600 text-white",
    ghost: "bg-neutral-800 hover:bg-neutral-700 text-neutral-200",
    // T9: soft danger look (same colors as the IconBtn-danger pattern), e.g. the logout button
    dangerSoft: "bg-red-900/60 hover:bg-red-800 text-neutral-200",
  }[variant];
  return (
    <button
      type={type}
      onClick={onClick}
      disabled={disabled}
      title={title}
      data-testid={testId}
      className={`rounded px-3 py-1.5 text-sm font-medium disabled:opacity-40 ${styles} ${className}`}
    >
      {children}
    </button>
  );
}

// MOD-387: shared icon button with title tooltip (pattern from UsersAdmin, now central)
// MOD-395: fixed 32x32 px square (h-8 w-8 = 32 px on the 4 px grid) with centered
// content, so all playlist action buttons share one exact size (D-085)
export function IconBtn({ testId, title, onClick, danger, softDanger, emerald, children, disabled }: {
  testId: string; title: string; onClick: () => void; danger?: boolean; softDanger?: boolean; emerald?: boolean; children: ReactNode; disabled?: boolean;
}) {
  // softDanger (D-605) is the soft danger look (bg-red-900/60 hover:bg-red-800), same as danger
  const color = danger || softDanger
    ? "bg-red-900/60 hover:bg-red-800"
    : emerald
      ? "bg-emerald-600 hover:bg-emerald-500 text-white"
      : "bg-neutral-800 hover:bg-neutral-700";
  return (
    <button
      onClick={onClick}
      disabled={disabled}
      title={title}
      data-testid={testId}
      className={`inline-flex h-8 w-8 shrink-0 items-center justify-center rounded text-xs ${color} disabled:opacity-40`}
    >
      {children}
    </button>
  );
}

export function Input(props: React.InputHTMLAttributes<HTMLInputElement>) {
  return (
    <input
      {...props}
      // B8: disabled state is clearly visible (greyed out + not-allowed cursor), matching the button pattern
      className={`rounded border border-neutral-700 bg-neutral-950 px-2 py-1.5 text-sm text-neutral-100 disabled:cursor-not-allowed disabled:opacity-40 ${props.className ?? ""}`}
    />
  );
}

export function Select(props: React.SelectHTMLAttributes<HTMLSelectElement>) {
  return (
    <select
      {...props}
      className={`rounded border border-neutral-700 bg-neutral-950 px-2 py-1.5 text-sm text-neutral-100 ${props.className ?? ""}`}
    />
  );
}

export function Toggle({
  checked,
  onChange,
  label,
  testId,
}: {
  checked: boolean;
  onChange: (v: boolean) => void;
  label: string;
  testId?: string;
}) {
  return (
    <label className="flex items-center gap-2 text-sm">
      <input
        type="checkbox"
        checked={checked}
        data-testid={testId}
        onChange={(e) => onChange(e.target.checked)}
        className="h-4 w-4 accent-emerald-500"
      />
      {label}
    </label>
  );
}

export function formatDuration(ms: number): string {
  const totalSec = Math.round(ms / 1000);
  const hours = Math.floor(totalSec / 3600);
  const min = Math.floor((totalSec % 3600) / 60);
  const sec = totalSec % 60;
  // D-465: from one hour on show h:mm:ss so long eta values stay readable
  return hours > 0 ? `${hours}:${String(min).padStart(2, "0")}:${String(sec).padStart(2, "0")}` : `${min}:${String(sec).padStart(2, "0")}`;
}

export function formatSec(sec: number): string {
  const min = Math.floor(sec / 60);
  const s = sec % 60;
  return `${min}:${String(s).padStart(2, "0")}`;
}
