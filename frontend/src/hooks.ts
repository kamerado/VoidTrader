import { useCallback, useSyncExternalStore } from "react";
import type { FeedStatus, Snapshot } from "./api";
import { stream, type ConnectionState } from "./stream";

/** Live quote snapshot for one instrument (subscribes while mounted). */
export function useQuote(instrumentId: string | undefined): Snapshot | undefined {
  const subscribe = useCallback(
    (cb: () => void) => (instrumentId ? stream.subscribeQuote(instrumentId, cb) : () => {}),
    [instrumentId],
  );
  return useSyncExternalStore(subscribe, () =>
    instrumentId ? stream.quotes.get(instrumentId) : undefined,
  );
}

export function useFeedStatuses(): Record<string, FeedStatus> {
  return useSyncExternalStore(
    (cb) => stream.onStatus(cb),
    () => stream.statuses,
  );
}

export function useStreamState(): { state: ConnectionState; generation: number } {
  const state = useSyncExternalStore(
    (cb) => stream.onState(cb),
    () => stream.state,
  );
  return { state, generation: stream.generation };
}
