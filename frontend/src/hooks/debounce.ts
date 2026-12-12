import { useEffect, useState } from "react";

// MOD-381/D-076: pure debounce hook - the returned value only updates after
// `value` stayed unchanged for `delayMs` (used for the search field, 400 ms)
export function useDebouncedValue<T>(value: T, delayMs: number): T {
  const [debounced, setDebounced] = useState(value);
  useEffect(() => {
    const id = setTimeout(() => setDebounced(value), delayMs);
    return () => clearTimeout(id);
  }, [value, delayMs]);
  return debounced;
}
