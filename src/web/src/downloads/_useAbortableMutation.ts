// 绑定组件生命周期的可取消写请求；组件卸载或重新触发时中止在途请求，默认禁止自动重试。
import { useEffect, useRef } from "react";
import {
  useMutation,
  type UseMutationOptions,
  type UseMutationResult,
} from "@tanstack/react-query";

/**
 * 创建跟随组件卸载自动取消信号的单次写请求 Mutation。
 * @param work - 接收提交参数与 AbortSignal 的异步写操作。
 * @param options - 透传给 useMutation 的生命周期回调（不含 mutationFn 与 retry）。
 * @returns 标准 TanStack Query UseMutationResult，retry 固定为 false。
 */
export function useAbortableMutation<TData, TVariables = void, TContext = unknown>(
  work: (variables: TVariables, signal: AbortSignal) => Promise<TData>,
  options?: Omit<UseMutationOptions<TData, Error, TVariables, TContext>, "mutationFn" | "retry">,
): UseMutationResult<TData, Error, TVariables, TContext> {
  const active = useRef<AbortController | null>(null);
  useEffect(
    () => () => {
      active.current?.abort();
    },
    [],
  );
  return useMutation<TData, Error, TVariables, TContext>({
    ...options,
    mutationFn: async (variables) => {
      active.current?.abort();
      const controller = new AbortController();
      active.current = controller;
      try {
        return await work(variables, controller.signal);
      } finally {
        if (active.current === controller) {
          active.current = null;
        }
      }
    },
    retry: false,
  });
}
