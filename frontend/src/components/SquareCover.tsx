// C3: large square cover as its own column next to the content. The square side is
// measured from the LEFT CONTENT COLUMN (previousElementSibling), never from the row
// that contains the cover itself, so the cover can never grow the card (no feedback).
import { useEffect, useRef, useState } from "react";

export function SquareCover({ src, testId, className = "" }: { src: string; testId: string; className?: string }) {
  const wrapperRef = useRef<HTMLDivElement>(null);
  const [size, setSize] = useState(0);

  useEffect(() => {
    const content = wrapperRef.current?.previousElementSibling;
    if (!content) return;
    const update = () => setSize(content.clientHeight);
    update();
    const observer = new ResizeObserver(update);
    observer.observe(content);
    return () => observer.disconnect();
  }, []);

  return (
    <div
      ref={wrapperRef}
      className={`shrink-0 self-start ${className}`}
      style={size > 0 ? { width: size, height: size } : undefined}
    >
      <img src={src} alt="" className="h-full w-full rounded object-cover" data-testid={testId} />
    </div>
  );
}
