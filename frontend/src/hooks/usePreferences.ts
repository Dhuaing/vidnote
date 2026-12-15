import { useCallback, useEffect, useState } from 'react';
import type { PalettePreference, Preferences, ReadingSize, ThemePreference } from '../lib/types';

function readPreferences(): Preferences {
  const prefs: Preferences = { theme: 'system', size: 'normal', palette: 'cobalt' };
  try {
    const theme = localStorage.getItem('vidnote.ui.theme') as ThemePreference | null;
    const size = localStorage.getItem('vidnote.ui.size') as ReadingSize | null;
    const palette = localStorage.getItem('vidnote.ui.palette') as PalettePreference | null;
    if (theme && ['system', 'light', 'dark'].includes(theme)) prefs.theme = theme;
    if (size && ['compact', 'normal', 'large'].includes(size)) prefs.size = size;
    if (palette && ['cobalt', 'indigo', 'paper', 'sage', 'ink'].includes(palette)) {
      prefs.palette = palette;
    }
  } catch {
    // ignore storage errors
  }
  return prefs;
}

export function usePreferences(notify: (message: string, kind?: 'success' | 'error' | 'info') => void) {
  const [preferences, setPreferences] = useState<Preferences>(readPreferences);

  useEffect(() => {
    const apply = () => {
      const resolved =
        preferences.theme === 'system'
          ? window.matchMedia('(prefers-color-scheme: dark)').matches
            ? 'dark'
            : 'light'
          : preferences.theme;
      document.documentElement.dataset.theme = resolved;
      document.documentElement.dataset.readingSize = preferences.size;
      document.documentElement.dataset.palette = preferences.palette;
    };
    apply();
    const mq = window.matchMedia('(prefers-color-scheme: dark)');
    const onChange = () => {
      if (preferences.theme === 'system') apply();
    };
    mq.addEventListener('change', onChange);
    return () => mq.removeEventListener('change', onChange);
  }, [preferences]);

  const updatePreferences = useCallback(
    (patch: Partial<Preferences>) => {
      setPreferences((prev) => {
        const next = { ...prev, ...patch };
        try {
          if (patch.theme) localStorage.setItem('vidnote.ui.theme', patch.theme);
          if (patch.size) localStorage.setItem('vidnote.ui.size', patch.size);
          if (patch.palette) localStorage.setItem('vidnote.ui.palette', patch.palette);
        } catch {
          // ignore
        }
        return next;
      });
      notify('阅读偏好已更新。');
    },
    [notify],
  );

  const cycleTheme = useCallback(() => {
    const order: ThemePreference[] = ['system', 'light', 'dark'];
    const next = order[(order.indexOf(preferences.theme) + 1) % order.length];
    updatePreferences({ theme: next });
  }, [preferences.theme, updatePreferences]);

  const cycleReadingSize = useCallback(() => {
    const order: ReadingSize[] = ['compact', 'normal', 'large'];
    const next = order[(order.indexOf(preferences.size) + 1) % order.length];
    updatePreferences({ size: next });
  }, [preferences.size, updatePreferences]);

  return { preferences, updatePreferences, cycleTheme, cycleReadingSize };
}
