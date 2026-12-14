// block 6: large square cover that dynamically matches the height of its card.
// A stretched flex item has no definite height during width resolution, so
// aspect-ratio alone cannot derive the width; the row height is measured via
// ResizeObserver and applied as an explicit square size instead.
import { useEffect, useRef, useState } from "react";

export function SquareCover({ src, testId, className = "" }: { src: string; testId: string; className?: string }) {
  const wrapperRef = useRef<HTMLDivElement>(null);
  const [size, setSize] = useState(0);

  useEffect(() => {
    const row = wrapperRef.current?.parentElement;
    if (!row) return;
    const update = () => setSize(row.clientHeight);
    update();
    const observer = new ResizeObserver(update);
    observer.observe(row);
    return () => observer.disconnect();
  }, []);

  return (
    <div
      ref={wrapperRef}
      className={`shrink-0 self-stretch ${className}`}
      style={size > 0 ? { width: size, height: size } : undefined}
    >
      <img src={src} alt="" className="h-full w-full rounded object-cover" data-testid={testId} />
    </div>
  );
}
