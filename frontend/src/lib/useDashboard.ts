'use client';

import { useCallback, useEffect, useSyncExternalStore } from 'react';
import { dashboard } from './api';
import type { DashboardPayload } from './types';

const TTL_MS = 5000;

interface DashboardSnapshot {
  data: DashboardPayload | null;
  error: string | null;
  loading: boolean;
  refreshing: boolean;
  fetchedAt: number;
}

interface Entry {
  snapshot: DashboardSnapshot;
  pending: Promise<DashboardPayload | null> | null;
  listeners: Set<() => void>;
}

const INITIAL: DashboardSnapshot = {
  data: null,
  error: null,
  loading: true,
  refreshing: false,
  fetchedAt: 0,
};

const entries = new Map<string, Entry>();

function entryFor(timeWindow: string): Entry {
  let entry = entries.get(timeWindow);
  if (!entry) {
    entry = { snapshot: INITIAL, pending: null, listeners: new Set() };
    entries.set(timeWindow, entry);
  }
  return entry;
}

function publish(entry: Entry, patch: Partial<DashboardSnapshot>) {
  entry.snapshot = { ...entry.snapshot, ...patch };
  entry.listeners.forEach((listener) => listener());
}

function errorMessage(err: unknown): string {
  return err instanceof Error ? err.message : 'Unable to reach the SENTRA backend';
}

export function loadDashboard(
  timeWindow: string,
  options: { force?: boolean; quiet?: boolean } = {},
): Promise<DashboardPayload | null> {
  const entry = entryFor(timeWindow);
  if (entry.pending) return entry.pending;
  const { data, fetchedAt } = entry.snapshot;
  if (!options.force && data && Date.now() - fetchedAt < TTL_MS) {
    return Promise.resolve(data);
  }
  const quiet = options.quiet === true;
  publish(entry, {
    loading: entry.snapshot.data === null && !quiet,
    refreshing: quiet,
  });
  entry.pending = dashboard(timeWindow)
    .then((payload) => {
      publish(entry, {
        data: payload,
        error: null,
        loading: false,
        refreshing: false,
        fetchedAt: Date.now(),
      });
      return payload;
    })
    .catch((err) => {
      publish(entry, {
        error: errorMessage(err),
        loading: false,
        refreshing: false,
      });
      return null;
    })
    .finally(() => {
      entry.pending = null;
    });
  return entry.pending;
}

function subscribeDashboard(timeWindow: string, listener: () => void) {
  const entry = entryFor(timeWindow);
  entry.listeners.add(listener);
  return () => {
    entry.listeners.delete(listener);
  };
}

function snapshotFor(timeWindow: string): DashboardSnapshot {
  return entryFor(timeWindow).snapshot;
}

function getServerSnapshot(): DashboardSnapshot {
  return INITIAL;
}

export function useDashboard(timeWindow: string, pollIntervalMs?: number) {
  const subscribe = useCallback(
    (listener: () => void) => subscribeDashboard(timeWindow, listener),
    [timeWindow],
  );
  const getSnapshot = useCallback(() => snapshotFor(timeWindow), [timeWindow]);
  const snapshot = useSyncExternalStore(subscribe, getSnapshot, getServerSnapshot);
  const reload = useCallback(() => loadDashboard(timeWindow, { force: true }), [timeWindow]);

  useEffect(() => {
    void loadDashboard(timeWindow);
  }, [timeWindow]);

  useEffect(() => {
    if (!pollIntervalMs) return;
    const id = globalThis.setInterval(() => {
      void loadDashboard(timeWindow, { quiet: true, force: true });
    }, pollIntervalMs);
    return () => globalThis.clearInterval(id);
  }, [timeWindow, pollIntervalMs]);

  return { ...snapshot, reload };
}
