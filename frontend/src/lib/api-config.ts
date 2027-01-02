// Resolves the backend base URL this frontend build should call.
//
// Pulled out of routes/index.tsx into a pure, dependency-free function
// so the resolution logic itself can be unit tested (see
// api-config.test.ts) without needing to render the whole dashboard.
//
// RULE: an explicit VITE_API_URL is used as given. A public page whose
// build still points at loopback (or has no URL) calls the scanner
// API instead, because the visitor's own machine is not the backend.
// Local development with no URL still falls back to localhost only.
export const LOCAL_DEV_FALLBACK_API_URL = "http://localhost:8000"
export const PUBLIC_API_ORIGIN = "https://api.lintonbeautynrb.org"

export interface ApiConfigEnv {
  /** import.meta.env.VITE_API_URL */
  VITE_API_URL?: string
}

export interface ApiConfig {
  /** Full URL to GET arbitrage opportunities from. */
  apiUrl: string
  /** Full URL to GET collector/engine health from. */
  statusUrl: string
  /**
   * True when VITE_API_URL was not provided and the local-dev-only
   * fallback was used instead. In a production build this indicates a
   * missing Vercel environment variable, not a valid deployment state.
   */
  usedLocalDevFallback: boolean
}

function hostnameOf(url: string): string {
  try {
    return new URL(url).hostname
  } catch {
    return ""
  }
}

export function isLoopbackHost(host: string): boolean {
  const name = host.trim().toLowerCase().replace(/^\[|\]$/g, "")
  return name === "localhost" || name === "127.0.0.1" || name === "::1"
}

export function isLoopbackUrl(url: string): boolean {
  return isLoopbackHost(hostnameOf(url))
}

export function resolveApiConfig(env: ApiConfigEnv, pageHost?: string): ApiConfig {
  const configured = (env.VITE_API_URL ?? "").trim().replace(/\/+$/, "")
  const pageIsPublic = Boolean(pageHost) && !isLoopbackHost(pageHost ?? "")
  const configuredIsLoopback = configured !== "" && isLoopbackUrl(configured)
  let rawBase: string
  let usedLocalDevFallback = false
  if (pageIsPublic && (configured === "" || configuredIsLoopback)) {
    rawBase = PUBLIC_API_ORIGIN
  } else if (configured === "") {
    rawBase = LOCAL_DEV_FALLBACK_API_URL
    usedLocalDevFallback = true
  } else {
    rawBase = configured
  }
  const apiUrl = rawBase.endsWith("/opportunities") ? rawBase : `${rawBase}/opportunities`
  const statusUrl = apiUrl.replace(/\/opportunities\/?$/, "") + "/status"

  return { apiUrl, statusUrl, usedLocalDevFallback }
}

export function publicScannerUrl(url: string): string {
  const parsed = new URL(url)
  const target = new URL(PUBLIC_API_ORIGIN)
  parsed.protocol = target.protocol
  parsed.hostname = target.hostname
  parsed.port = target.port
  return parsed.toString()
}

export async function fetchScanner(url: string, init?: RequestInit): Promise<Response> {
  if (!isLoopbackUrl(url)) {
    return fetch(url, init)
  }
  try {
    return await fetch(url, init)
  } catch (error) {
    try {
      return await fetch(publicScannerUrl(url), init)
    } catch {
      throw error
    }
  }
}
