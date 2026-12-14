// 数据集检查与权重登记共用远程搜索，跨页保留已选名称。
import { useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useAccountClient, useCurrentAccount } from "../accounts/runtime";
import { listDatasets } from "../api/datasets";

const DATASET_SEARCH_LIMIT = 50;
const DATASET_SEARCH_DEBOUNCE_MS = 200;

interface RemoteDatasetSelectResult {
  readonly options: { value: string; label: string }[];
  readonly loading: boolean;
  readonly onSearch: (raw: string) => void;
  readonly recordSelection: (nextIds: readonly string[]) => void;
}

export function useRemoteDatasetSelectOptions(
  selectedIds: readonly string[],
  initialDatasetNames?: Readonly<Record<string, string>>,
): RemoteDatasetSelectResult {
  const client = useAccountClient();
  const identity = useCurrentAccount();
  const [keyword, setKeyword] = useState("");
  const [knownLabels, setKnownLabels] = useState<Record<string, string>>(() => {
    const initial: Record<string, string> = {};
    for (const [id, name] of Object.entries(initialDatasetNames ?? {})) {
      if (id && name) initial[id] = `${name} (${id})`;
    }
    return initial;
  });
  const timerRef = useRef<number | undefined>(undefined);
  useEffect(
    () => () => {
      window.clearTimeout(timerRef.current);
    },
    [],
  );

  const datasetsQuery = useQuery({
    queryKey: ["models", identity.data?.account_id, "dataset-options", keyword],
    enabled: !!identity.data,
    queryFn: ({ signal }) =>
      listDatasets({
        client,
        payload: { q: keyword || undefined, limit: DATASET_SEARCH_LIMIT, offset: 0 },
        signal,
      }),
    placeholderData: (previous) => previous,
    staleTime: 60_000,
    retry: false,
    refetchOnWindowFocus: false,
  });

  const currentItems = datasetsQuery.data?.items;
  const [syncedItems, setSyncedItems] = useState<typeof currentItems>(undefined);
  if (currentItems && currentItems !== syncedItems) {
    setSyncedItems(currentItems);
    const additions: Record<string, string> = {};
    for (const item of currentItems) {
      if (item.dataset_id) {
        const label = `${item.name} (${item.dataset_id})`;
        if (knownLabels[item.dataset_id] !== label) additions[item.dataset_id] = label;
      }
    }
    if (Object.keys(additions).length > 0) {
      setKnownLabels((prev) => ({ ...prev, ...additions }));
    }
  }

  const currentIds = new Set(
    (currentItems ?? []).flatMap((item) => (item.dataset_id ? [item.dataset_id] : [])),
  );
  const unresolvedIds = selectedIds.filter(
    (id) => Boolean(id) && !currentIds.has(id) && !knownLabels[id],
  );
  const resolvedMissingQuery = useQuery({
    queryKey: ["models", identity.data?.account_id, "dataset-resolve", unresolvedIds],
    enabled: !!identity.data && !datasetsQuery.isPending && unresolvedIds.length > 0,
    queryFn: async ({ signal }) => {
      const pages = await Promise.all(
        unresolvedIds.slice(0, 20).map((id) =>
          listDatasets({
            client,
            payload: { q: id, limit: DATASET_SEARCH_LIMIT, offset: 0 },
            signal,
          }),
        ),
      );
      const found: Record<string, string> = {};
      for (const page of pages) {
        for (const item of page.items) {
          if (item.dataset_id) found[item.dataset_id] = `${item.name} (${item.dataset_id})`;
        }
      }
      return found;
    },
    staleTime: 60_000,
    retry: false,
    refetchOnWindowFocus: false,
  });

  const remoteOptions = (currentItems ?? [])
    .filter((item): item is typeof item & { dataset_id: string } => Boolean(item.dataset_id))
    .map((item) => ({
      value: item.dataset_id,
      label: `${item.name} (${item.dataset_id})`,
    }));

  const preservedSelectedOptions = selectedIds
    .filter((id) => !remoteOptions.some((opt) => opt.value === id))
    .map((id) => ({
      value: id,
      label: knownLabels[id] ?? resolvedMissingQuery.data?.[id] ?? id,
    }));

  function handleSearch(raw: string): void {
    window.clearTimeout(timerRef.current);
    const trimmed = raw.trim();
    if (!trimmed) {
      setKeyword("");
      return;
    }
    timerRef.current = window.setTimeout(() => {
      setKeyword(trimmed);
    }, DATASET_SEARCH_DEBOUNCE_MS);
  }

  function recordSelection(nextIds: readonly string[]): void {
    const updates: Record<string, string> = {};
    for (const opt of remoteOptions) {
      if (nextIds.includes(opt.value)) updates[opt.value] = opt.label;
    }
    if (Object.keys(updates).length > 0) {
      setKnownLabels((prev) => ({ ...prev, ...updates }));
    }
  }

  return {
    options: [...preservedSelectedOptions, ...remoteOptions],
    loading: datasetsQuery.isFetching || resolvedMissingQuery.isFetching,
    onSearch: handleSearch,
    recordSelection,
  };
}
