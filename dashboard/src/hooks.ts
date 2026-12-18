import { useCallback, useEffect, useRef, useState } from 'react';

interface Loaded<T> {
  data: T | null;
  error: string | null;
  loading: boolean;
  reload: () => void;
}

/**
 * Loads `fn` once, then every `intervalMs` (0 = no polling). Polling pauses while
 * the tab is hidden. Changing `key` reloads immediately.
 */
export function useLoad<T>(fn: () => Promise<T>, intervalMs = 0, key = ''): Loaded<T> {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const fnRef = useRef(fn);
  fnRef.current = fn;

  const reload = useCallback(() => {
    setLoading(true);
    fnRef
      .current()
      .then((d) => {
        setData(d);
        setError(null);
      })
      .catch((e: Error) => setError(e.message))
      .finally(() => setLoading(false));
  }, []);

  useEffect(() => {
    reload();
    if (!intervalMs) return;
    const id = window.setInterval(() => {
      if (document.visibilityState === 'visible') reload();
    }, intervalMs);
    return () => window.clearInterval(id);
  }, [reload, intervalMs, key]);

  return { data, error, loading, reload };
}
