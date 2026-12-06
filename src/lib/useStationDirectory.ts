// @ts-nocheck
import { useEffect, useState } from 'react';
import { getWorkspaceId } from '../utils';
import { sortCitiesWithLanorangeFirst } from './workbench';

const defaultFetch = (url: string, init?: RequestInit) => {
  const headers = new Headers(init?.headers);
  headers.set('x-workspace-id', encodeURIComponent(getWorkspaceId()));
  return fetch(url, { ...init, headers });
};

export interface StationDirectory {
  cities: Array<{ id: string; name: string; status?: string; station_count?: number | null; [key: string]: any }>;
  stations?: Array<any>;
  status?: string;
  fetched_at?: string;
  message?: string;
  [key: string]: any;
}

export type DirectoryStation = any;

interface DirectoryCacheEntry {
  data: StationDirectory | null;
  timestamp: number;
  inflight?: Promise<StationDirectory>;
}

const directoryCache = new Map<string, DirectoryCacheEntry>();
const DIRECTORY_CACHE_TTL_MS = 120_000;

export function useStationDirectory(
  platform: any,
  fetcher: any = defaultFetch,
  enabled = true,
): { data: StationDirectory | null; error: string; refresh: () => void } {
  const cacheKey = `${getWorkspaceId()}:${String(platform)}`;
  const [data, setData] = useState<StationDirectory | null>(
    () => directoryCache.get(cacheKey)?.data ?? directoryCache.get(String(platform))?.data ?? null,
  );
  const [error, setError] = useState('');
  const [reload, setReload] = useState(0);

  useEffect(() => {
    if (!enabled) return;
    let disposed = false;
    let timer: any;
    let generation = 0;
    const controller = new AbortController();

    async function read(refresh = false) {
      const request = ++generation;
      try {
        const now = Date.now();
        const existing = directoryCache.get(cacheKey);
        let nextValue: StationDirectory;

        const existingIsPending =
          existing?.data?.status === 'loading' || existing?.data?.status === 'syncing';
        if (!refresh && existing?.data && !existingIsPending && now - existing.timestamp < DIRECTORY_CACHE_TTL_MS) {
          nextValue = existing.data;
        } else if (!refresh && existing?.inflight) {
          nextValue = await existing.inflight;
        } else {
          const inflightPromise = (async () => {
            const response = await fetcher(
              `/api/workbench/station-directory?platform=${platform}${refresh ? '&refresh=1' : ''}`,
              { signal: AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]) },
            );
            const value = await response.json();
            if (!response.ok) throw Error(typeof value.detail === 'string' ? value.detail : '目录暂不可用');
            const normalized =
              platform === 'xiaoxiang' && Array.isArray(value?.cities)
                ? { ...value, cities: sortCitiesWithLanorangeFirst(value.cities) }
                : value;
            const normalizedIsPending =
              normalized?.status === 'loading' || normalized?.status === 'syncing';
            if (normalizedIsPending) {
              directoryCache.delete(cacheKey);
            } else {
              directoryCache.set(cacheKey, {
                data: normalized,
                timestamp: Date.now(),
              });
            }
            return normalized;
          })();

          directoryCache.set(cacheKey, {
            data: existing?.data ?? null,
            timestamp: existing?.timestamp ?? 0,
            inflight: inflightPromise,
          });

          try {
            nextValue = await inflightPromise;
          } finally {
            const latest = directoryCache.get(cacheKey);
            if (latest?.inflight === inflightPromise) {
              delete latest.inflight;
            }
          }
        }

        if (!disposed && request === generation) {
          setData(prev => {
            if (prev === nextValue) return prev;
            const prevSig = prev
              ? `${prev.status || ''}|${prev.fetched_at || ''}|${prev.cities?.length || 0}|${prev.stations?.length || 0}`
              : '';
            const nextSig = nextValue
              ? `${nextValue.status || ''}|${nextValue.fetched_at || ''}|${nextValue.cities?.length || 0}|${nextValue.stations?.length || 0}`
              : '';
            return prevSig && prevSig === nextSig ? prev : nextValue;
          });
          setError(prev => (prev === '' ? prev : ''));
          const isPendingSync = nextValue?.status === 'loading' || nextValue?.status === 'syncing';
          if (isPendingSync && typeof document !== 'undefined' && document.visibilityState === 'visible') {
            timer = setTimeout(() => void read(false), 6000);
          }
        }
      } catch (problem) {
        if (!disposed && request === generation) {
          setError(problem instanceof Error ? problem.message : '站点目录暂不可用');
        }
      }
    }

    const changed = (event: any) => {
      const source = event.detail?.source;
      if (source && source !== platform) return;
      clearTimeout(timer);
      directoryCache.delete(cacheKey);
      setData(null);
      void read(true);
    };

    window.addEventListener('workbench:platform-session-changed', changed);
    if (reload > 0) {
      directoryCache.delete(cacheKey);
      setData(null);
    }
    void read(reload > 0);

    return () => {
      disposed = true;
      controller.abort();
      clearTimeout(timer);
      window.removeEventListener('workbench:platform-session-changed', changed);
    };
  }, [platform, reload, enabled]);

  return {
    data,
    error,
    refresh: () => setReload(value => value + 1),
  };
}

export function abbreviateStationName(rawName: string): string {
  const original = String(rawName || '').trim();
  if (!original) return '';
  let text = original;
  // 1. 去掉末尾常见业务标签（兼容全角/半角括号与奇怪空格）
  text = text.replace(/[_－-]\s*(新专送|专送|众包|城代|高校配送|店配站|校内站)\s*$/u, '');
  text = text.replace(/[（(]\s*(高校配送|店配站|校内站|高[校校]配送|[\u2f00-\u2fdf]校配送)\s*[）)]\s*$/u, '');
  text = text.replace(/[（(]\s*[^（）()]*配送\s*[）)]\s*$/u, '');
  // 2. 去掉末尾门店/站点编码（如 -HZ1015, -SZ0304, -ST0006, -CZ4001）
  text = text.replace(/[-－_]\s*[A-Za-z]{1,6}\d{2,8}\s*$/u, '');

  // 3. 按连字符拆分，去掉品牌/项目/公司/城市/区县前缀
  const parts = text.split(/[-－]/).map(part => part.trim()).filter(Boolean);
  if (parts.length >= 2) {
    const isPrefix = (segment: string) => (
      /^(小象超市|小象|淘宝闪购|淘闪专送|淘闪城代|淘闪高校|闪购城代|闪购高校|京速达|美团|饿了么|沃尔玛|山姆|盒马|叮咚|永辉)$/u.test(segment)
      || /麻豆人$/u.test(segment)
      || /(省|市|区|县)$/u.test(segment)
      || /^[\u4e00-\u9fa5]{2,4}$/u.test(segment)
    );
    let startIdx = 0;
    while (startIdx < parts.length - 1 && isPrefix(parts[startIdx])) {
      startIdx += 1;
    }
    text = parts.slice(startIdx).join('-');
  }

  // 4. 清理残留的末尾业务标签
  text = text.replace(/[_－-]\s*(新专送|专送|众包)\s*$/u, '').trim();
  return text || original;
}

function normalizeCityKey(value: any): string {
  return String(value || '').trim().replace(/市$/, '');
}

export function getCityStations(
  directory: any,
  city: any,
  projectFilter?: { codes?: string[]; names?: string[] },
): Array<{ id: string; name: string; shortName: string }> {
  const allStations = Array.isArray(directory?.stations) ? directory.stations : [];
  if (allStations.length === 0) return [];
  const cityKey = String(city || '').trim();
  const normalizedTarget = normalizeCityKey(cityKey);
  const filterCodes = projectFilter?.codes?.length ? new Set(projectFilter.codes) : null;
  const filterNames = projectFilter?.names?.length ? new Set(projectFilter.names) : null;
  const hasProjectFilter = Boolean(filterCodes || filterNames);

  const seen = new Set<string>();
  const result: Array<{ id: string; name: string; shortName: string }> = [];
  for (const station of allStations) {
    if (!station) continue;
    const sid = String(station.city_id ?? '').trim();
    const sCity = String(station.city ?? '').trim();
    const cityMatches =
      (sid && sid === cityKey) ||
      (sCity && (sCity === cityKey || normalizeCityKey(sCity) === normalizedTarget));
    if (!cityMatches) continue;
    if (hasProjectFilter) {
      const pCode = String(station.project_code ?? '').trim();
      const pName = String(station.project_name ?? '').trim();
      const codeMatch = filterCodes && pCode && filterCodes.has(pCode);
      const nameMatch = filterNames && pName && filterNames.has(pName);
      if (!codeMatch && !nameMatch) continue;
    }
    const rawName = String(station.name || '').trim();
    const stationId = String(station.id || rawName).trim();
    const dedupKey = stationId || rawName;
    if (!rawName || seen.has(dedupKey)) continue;
    seen.add(dedupKey);
    result.push({
      id: stationId,
      name: rawName,
      shortName: abbreviateStationName(rawName),
    });
  }
  return result;
}

export function stationCountText(
  directory: any,
  city: any,
  projectFilter?: { codes?: string[]; names?: string[] },
) {
  if (projectFilter && (projectFilter.codes?.length || projectFilter.names?.length)) {
    const filtered = getCityStations(directory, city, projectFilter);
    if (directory?.status === 'loading' && filtered.length === 0) {
      return '待同步';
    }
    return `${filtered.length}站`;
  }
  const matching = directory?.cities?.filter((value: any) => value.id === city || value.name === city) || [];
  if (matching.length !== 1 || matching[0].station_count === null || matching[0].station_count === undefined) {
    return '待同步';
  }
  return `${matching[0].station_count}站`;
}
