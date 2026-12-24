import { useEffect, useState } from 'react';
import { fetchYerenBook } from '../data/client';
import type { YerenBook } from '../data/types';

interface HookState {
  data: YerenBook | null;
  error: string | null;
  isLoading: boolean;
}

/** 野人交易心法书稿：进入页面请求一次，失败保留上一次成功数据。纯展示，无轮询。 */
export function useYerenBook() {
  const [state, setState] = useState<HookState>({ data: null, error: null, isLoading: true });

  useEffect(() => {
    const controller = new AbortController();
    setState((prev) => ({ ...prev, isLoading: true, error: null }));
    fetchYerenBook(controller.signal)
      .then((data) => {
        if (!controller.signal.aborted) setState({ data, error: null, isLoading: false });
      })
      .catch((cause: unknown) => {
        if (controller.signal.aborted) return;
        const message = cause instanceof Error ? cause.message : '书稿加载失败';
        setState((prev) => ({ ...prev, isLoading: false, error: message }));
      });
    return () => controller.abort();
  }, []);

  return state;
}
