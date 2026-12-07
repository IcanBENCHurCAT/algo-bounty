'use client'

import { useSyncExternalStore } from 'react'

function subscribePopstate(callback: () => void) {
  window.addEventListener('popstate', callback)
  return () => window.removeEventListener('popstate', callback)
}

/**
 * Resolve a dynamic App Router route parameter, falling back to window.location.pathname
 * when serving static-export placeholder HTML (param === '_') via static host rewrites.
 */
export function useResolvedRouteParam(
  paramValue: string | string[] | undefined,
  parentSegment: string,
): string {
  const rawParam = Array.isArray(paramValue) ? paramValue[0] ?? '' : paramValue ?? ''
  const clientPath = useSyncExternalStore(
    subscribePopstate,
    () => window.location.pathname,
    () => '',
  )

  if (rawParam && rawParam !== '_') {
    return rawParam
  }
  if (!clientPath) {
    return ''
  }

  const segments = clientPath.split('/').filter(Boolean)
  const parentIdx = segments.lastIndexOf(parentSegment)
  const target = parentIdx >= 0 ? segments[parentIdx + 1] : undefined
  if (!target || target === '_') {
    return ''
  }
  try {
    return decodeURIComponent(target)
  } catch {
    return target
  }
}
