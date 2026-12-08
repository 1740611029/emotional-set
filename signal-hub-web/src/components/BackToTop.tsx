import { useEffect, useState } from 'react';
import type { RefObject } from 'react';

type BackToTopProps = {
  /** 页面级滚动容器（App 主内容 div） */
  scrollRef: RefObject<HTMLDivElement | null>;
};

/**
 * 右下角「返回顶部」按钮。
 * 主内容滚动超过阈值后显示，点击后平滑滚动回页面顶部。
 */
export function BackToTop({ scrollRef }: BackToTopProps) {
  const [visible, setVisible] = useState(false);

  useEffect(() => {
    const el = scrollRef.current;
    if (!el) return;

    const update = () => setVisible(el.scrollTop > 300);
    el.addEventListener('scroll', update, { passive: true });
    update(); // 挂载时同步一次，避免路由切换后状态滞后

    return () => el.removeEventListener('scroll', update);
  }, [scrollRef]);

  if (!visible) return null;

  return (
    <button
      type="button"
      title="返回顶部"
      aria-label="返回顶部"
      onClick={() => scrollRef.current?.scrollTo({ top: 0, behavior: 'smooth' })}
      className="fade-in fixed bottom-6 right-6 z-40 grid h-11 w-11 place-items-center rounded-full bg-brand-500 text-white shadow-lg transition-colors duration-200 hover:bg-brand-600 focus:outline-none focus-visible:ring-2 focus-visible:ring-brand-300"
    >
      <svg
        viewBox="0 0 24 24"
        className="h-5 w-5"
        fill="none"
        stroke="currentColor"
        strokeWidth={2}
        strokeLinecap="round"
        strokeLinejoin="round"
        aria-hidden="true"
      >
        <path d="M12 19V5M5 12l7-7 7 7" />
      </svg>
    </button>
  );
}
