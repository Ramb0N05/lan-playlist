// C3/C4: large square cover. Desktop (md+): own column on the right whose side equals
// the height of the LEFT CONTENT COLUMN (previousElementSibling) - never measured from
// the row containing the cover, so the cover can never grow the card (no feedback).
// Mobile (<md): own row below the content, pure CSS square (aspect-ratio), bounded by
// the card inner width; no measurement on mobile, so no feedback loop either.
import { useEffect, useRef, useState } from "react";

export function SquareCover({ src, testId, className = "", onClick }: { src: string; testId: string; className?: string; onClick?: () => void }) {
  const wrapperRef = useRef<HTMLDivElement>(null);
  const [size, setSize] = useState(0);
  const [isMobile, setIsMobile] = useState(() => window.matchMedia("(max-width: 767px)").matches);

  useEffect(() => {
    const mq = window.matchMedia("(max-width: 767px)");
    const onChange = () => setIsMobile(mq.matches);
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, []);

  useEffect(() => {
    if (isMobile) return; // mobile: CSS-only square, deliberately not measured
    const content = wrapperRef.current?.previousElementSibling;
    if (!content) return;
    const update = () => setSize(content.clientHeight);
    update();
    const observer = new ResizeObserver(update);
    observer.observe(content);
    return () => observer.disconnect();
  }, [isMobile]);

  if (isMobile) {
    return (
      // B7: capped at 300x300 via max-width/max-height, still square (aspect-ratio)
      <div className={`aspect-square w-full max-h-[300px] max-w-[300px] ${className}`}>
        {/* D-446: the large cover opens the song detail dialog on the public home */}
        <img src={src} alt="" className={`cover-img h-full w-full rounded object-cover ${onClick ? "cursor-pointer" : ""}`} data-testid={testId} onClick={onClick} />
      </div>
    );
  }

  return (
    <div
      ref={wrapperRef}
      // B7: side = min(measured content-column height, 300px) via max-width/max-height
      className={`max-h-[300px] max-w-[300px] shrink-0 self-start ${className}`}
      style={size > 0 ? { width: size, height: size } : undefined}
    >
      <img src={src} alt="" className={`cover-img h-full w-full rounded object-cover ${onClick ? "cursor-pointer" : ""}`} data-testid={testId} onClick={onClick} />
    </div>
  );
}
