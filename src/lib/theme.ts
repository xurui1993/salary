import { useCallback, useEffect, useState } from 'react';

export type ResolvedTheme = 'ink-ivory' | 'alabaster' | 'obsidian' | 'midnight';
export type ThemePreference = ResolvedTheme | 'system';

export interface ThemeOptionMeta {
  id: ResolvedTheme;
  label: string;
  enName: string;
  summary: string;
  mode: 'light' | 'dark';
  /** [sidebarBg, canvasBg, cardBg, accent] for miniature layout preview */
  preview: {
    sidebar: string;
    sidebarBorder: string;
    canvas: string;
    card: string;
    cardBorder: string;
    accent: string;
    ink: string;
  };
}

export const THEME_STORAGE_KEY = 'workbench_theme_v3';
export const DEFAULT_THEME_PREFERENCE: ThemePreference = 'alabaster';

export const THEME_OPTIONS: readonly ThemeOptionMeta[] = [
  {
    id: 'ink-ivory',
    label: '云岩钴蓝',
    enName: 'Slate Frost',
    summary: '瓷雾岩灰 · 普鲁士钴蓝',
    mode: 'light',
    preview: {
      sidebar: '#F5F8FC',
      sidebarBorder: '#E1E7F0',
      canvas: '#EEF1F6',
      card: '#FFFFFF',
      cardBorder: '#E2E7EF',
      accent: '#1E49B8',
      ink: '#0F172A',
    },
  },
  {
    id: 'alabaster',
    label: '暖瓷雅灰',
    enName: 'Warm Alabaster',
    summary: '暖石护眼 · 深松青点缀',
    mode: 'light',
    preview: {
      sidebar: '#EAE7DF',
      sidebarBorder: '#DDD8CD',
      canvas: '#F4F2ED',
      card: '#FCFBF8',
      cardBorder: '#E5E0D5',
      accent: '#0F766E',
      ink: '#1C1917',
    },
  },
  {
    id: 'obsidian',
    label: '曜石暗夜',
    enName: 'Obsidian Pro',
    summary: '极简深空 · 冰川蓝高对比',
    mode: 'dark',
    preview: {
      sidebar: '#10131A',
      sidebarBorder: '#1F2633',
      canvas: '#0B0D12',
      card: '#141821',
      cardBorder: '#242B3A',
      accent: '#38BDF8',
      ink: '#F1F5F9',
    },
  },
  {
    id: 'midnight',
    label: '深海岩蓝',
    enName: 'Midnight Slate',
    summary: '柔和岩蓝 · 夜间低疲劳',
    mode: 'dark',
    preview: {
      sidebar: '#111B2E',
      sidebarBorder: '#1F2F4D',
      canvas: '#0F172A',
      card: '#162137',
      cardBorder: '#263654',
      accent: '#60A5FA',
      ink: '#E2E8F0',
    },
  },
] as const;

const VALID_PREFERENCES = new Set<string>([
  'ink-ivory',
  'alabaster',
  'obsidian',
  'midnight',
  'system',
]);

export function isValidThemePreference(value: unknown): value is ThemePreference {
  return typeof value === 'string' && VALID_PREFERENCES.has(value);
}

export function isDarkTheme(theme: ResolvedTheme): boolean {
  return theme === 'obsidian' || theme === 'midnight';
}

export function getThemeMeta(theme: ResolvedTheme): ThemeOptionMeta {
  return (
    THEME_OPTIONS.find(item => item.id === theme) ??
    THEME_OPTIONS.find(item => item.id === 'alabaster') ??
    THEME_OPTIONS[0]
  );
}

export function getSystemPrefersDark(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
    return false;
  }
  return window.matchMedia('(prefers-color-scheme: dark)').matches;
}

export function resolveTheme(
  preference: ThemePreference,
  systemPrefersDark: boolean = getSystemPrefersDark(),
): ResolvedTheme {
  if (preference === 'system') {
    return systemPrefersDark ? 'obsidian' : 'alabaster';
  }
  return preference;
}

export function readStoredThemePreference(): ThemePreference {
  if (typeof window === 'undefined') return DEFAULT_THEME_PREFERENCE;
  try {
    const raw = window.localStorage.getItem(THEME_STORAGE_KEY);
    if (isValidThemePreference(raw)) return raw;
  } catch {
    // ignore storage access errors in restricted frames
  }
  return DEFAULT_THEME_PREFERENCE;
}

export function writeStoredThemePreference(preference: ThemePreference): void {
  if (typeof window === 'undefined') return;
  try {
    window.localStorage.setItem(THEME_STORAGE_KEY, preference);
  } catch {
    // ignore storage quota / privacy errors
  }
}

export function applyThemeToDocument(
  preference: ThemePreference,
  systemPrefersDark: boolean = getSystemPrefersDark(),
): ResolvedTheme {
  const resolved = resolveTheme(preference, systemPrefersDark);
  if (typeof document !== 'undefined') {
    const root = document.documentElement;
    const dark = isDarkTheme(resolved);
    root.dataset.theme = resolved;
    root.dataset.themePref = preference;
    root.dataset.themeMode = dark ? 'dark' : 'light';
    root.classList.toggle('dark', dark);
    root.style.colorScheme = dark ? 'dark' : 'light';
  }
  return resolved;
}

export function useWorkbenchTheme() {
  const [preference, setPreferenceState] = useState<ThemePreference>(() =>
    readStoredThemePreference(),
  );
  const [systemDark, setSystemDark] = useState<boolean>(() => getSystemPrefersDark());

  const resolvedTheme = resolveTheme(preference, systemDark);
  const dark = isDarkTheme(resolvedTheme);

  useEffect(() => {
    applyThemeToDocument(preference, systemDark);
  }, [preference, systemDark]);

  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return;
    const mq = window.matchMedia('(prefers-color-scheme: dark)');
    const onChange = (event: MediaQueryListEvent) => setSystemDark(event.matches);
    setSystemDark(mq.matches);
    mq.addEventListener('change', onChange);
    return () => mq.removeEventListener('change', onChange);
  }, []);

  useEffect(() => {
    if (typeof window === 'undefined') return;
    const onStorage = (event: StorageEvent) => {
      if (event.key === THEME_STORAGE_KEY && isValidThemePreference(event.newValue)) {
        setPreferenceState(event.newValue);
      }
    };
    window.addEventListener('storage', onStorage);
    return () => window.removeEventListener('storage', onStorage);
  }, []);

  const setPreference = useCallback((next: ThemePreference) => {
    writeStoredThemePreference(next);
    setPreferenceState(next);
    applyThemeToDocument(next);
  }, []);

  return {
    preference,
    resolvedTheme,
    isDark: dark,
    setPreference,
  };
}
