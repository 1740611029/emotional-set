import { useCallback, useEffect, useState } from 'react';
import { fetchSupportResistance } from '../data/supportResistance';
import type { SupportResistancePayload } from '../data/supportResistance';

interface HookState {
  data: SupportResistancePayload | null;
  error: string | null;
  isLoading: boolean;
}

export function useSupportResistance() {
  const [reload, setReload] = useState(0);
  const [state, setState] = useState<HookState>({ data: null, error: null, isLoading: true });

  useEffect(() => {
    const controller = new AbortController();
    setState((previous) => ({ ...previous, isLoading: true, error: null }));
    fetchSupportResistance(controller.signal)
      .then((data) => {
        if (!controller.signal.aborted) setState({ data, error: null, isLoading: false });
      })
      .catch((cause: unknown) => {
        if (controller.signal.aborted) return;
        const message = cause instanceof Error ? cause.message : '指数支撑压力加载失败';
        setState((previous) => ({ ...previous, isLoading: false, error: message }));
      });
    return () => controller.abort();
  }, [reload]);

  const refresh = useCallback(() => setReload((value) => value + 1), []);
  return { ...state, refresh };
}
