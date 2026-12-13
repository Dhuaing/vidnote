import { useCallback, useEffect, useRef, useState } from 'react';

export interface RouteState {
  path: string;
  params: URLSearchParams;
}

export function parseHash(): RouteState {
  const raw = window.location.hash.replace(/^#\/?/, '') || 'overview';
  const idx = raw.indexOf('?');
  return {
    path: idx < 0 ? raw : raw.slice(0, idx),
    params: new URLSearchParams(idx < 0 ? '' : raw.slice(idx + 1)),
  };
}

export function useHashRoute() {
  const [routeState, setRouteState] = useState<RouteState>(parseHash);
  const firstRouteRef = useRef(true);

  const navigate = useCallback((path: string) => {
    const hash = `#${path.startsWith('/') ? path : `/${path}`}`;
    if (window.location.hash === hash) {
      setRouteState(parseHash());
    } else {
      window.location.hash = hash;
    }
  }, []);

  useEffect(() => {
    const onHash = () => {
      const parsed = parseHash();
      setRouteState(parsed);
      window.scrollTo(0, 0);
    };
    window.addEventListener('hashchange', onHash);
    return () => window.removeEventListener('hashchange', onHash);
  }, []);

  // 路由切换后把焦点交给新页面标题，保留键盘与读屏用户的定位体验
  useEffect(() => {
    if (firstRouteRef.current) {
      firstRouteRef.current = false;
      return;
    }
    const heading = document.querySelector<HTMLElement>('#content h1');
    if (heading) {
      heading.focus({ preventScroll: true });
    } else {
      document.getElementById('content')?.focus({ preventScroll: true });
    }
  }, [routeState.path]);

  return { routeState, navigate };
}
