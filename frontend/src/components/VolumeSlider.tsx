// Reusable volume slider with the 150 ms coalescing of the former monitoring slider:
// the first change commits immediately, further changes inside the window are merged
// to the latest value and the final value is guaranteed to be committed within 150 ms.
import { useEffect, useRef, useState } from "react";

const VOLUME_COALESCE_MS = 150;

export function VolumeSlider({
  value,
  disabled = false,
  readOnly = false,
  onCommit,
  testId = "volume-slider",
  label,
}: {
  value: number;
  disabled?: boolean;
  readOnly?: boolean;
  onCommit: (percent: number) => void;
  testId?: string;
  label: string;
}) {
  const [local, setLocal] = useState(value);
  useEffect(() => setLocal(value), [value]);

  const lastSentRef = useRef(0);
  const pendingRef = useRef<number | null>(null);
  const timerRef = useRef<number | undefined>(undefined);

  const flush = () => {
    timerRef.current = undefined;
    const pending = pendingRef.current;
    pendingRef.current = null;
    if (pending !== null) {
      lastSentRef.current = Date.now();
      onCommit(pending);
    }
  };

  const handleChange = (v: number) => {
    setLocal(v);
    const now = Date.now();
    if (now - lastSentRef.current >= VOLUME_COALESCE_MS) {
      lastSentRef.current = now;
      onCommit(v);
    } else {
      pendingRef.current = v;
      if (timerRef.current === undefined) {
        timerRef.current = window.setTimeout(flush, VOLUME_COALESCE_MS - (now - lastSentRef.current));
      }
    }
  };

  useEffect(() => () => {
    if (timerRef.current !== undefined) window.clearTimeout(timerRef.current);
  }, []);

  return (
    <div className="min-w-64 flex-1">
      <label className="text-sm" htmlFor={testId}>
        {label}: {local} %
      </label>
      <input
        id={testId}
        type="range"
        min={0}
        max={100}
        value={local}
        data-testid={testId}
        onChange={(e) => handleChange(Number(e.target.value))}
        disabled={disabled || readOnly}
        readOnly={readOnly}
        aria-readonly={readOnly}
        className="w-full"
      />
    </div>
  );
}
