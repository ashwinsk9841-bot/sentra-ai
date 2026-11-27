import { NextRequest, NextResponse } from 'next/server';

/**
 * Same-origin proxy to the SENTRA AI Python backend.
 *
 * The browser only ever calls `/api/*` on its own origin. The real backend URL
 * is read from `SENTRA_API_URL` (server-side only), so no hostname, port or
 * secret is shipped to the client.
 *
 * In production `SENTRA_API_URL` is required: a missing value is reported as a
 * configuration error rather than silently falling back to localhost, which
 * would look like a healthy app in preview deployments and then fail in prod.
 */

export const dynamic = 'force-dynamic';

const DEV_BACKEND = 'http://127.0.0.1:8787';

/** Reads are cheap dashboard polls; writes may invoke the LLM and take longer. */
const READ_TIMEOUT_MS = Number(process.env.SENTRA_API_TIMEOUT_MS ?? 20_000);
const WRITE_TIMEOUT_MS = Number(process.env.SENTRA_API_WRITE_TIMEOUT_MS ?? 60_000);
const JSON_CONTENT_TYPE = 'application/json; charset=utf-8';

function redact(text: string): string {
  return text
    .replace(/Bearer\s+[^\s]+/gi, 'Bearer [REDACTED]')
    .replace(/\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+/g, '[REDACTED]')
    .replace(/\b(?:sk-|sb_secret_)[A-Za-z0-9_-]+/gi, '[REDACTED]')
    .replace(/(https?:\/\/)[^/\s:@]+:[^/\s@]+@/gi, '$1[REDACTED]@');
}

function errorId(): string {
  if (typeof globalThis.crypto?.randomUUID === 'function') {
    return globalThis.crypto.randomUUID();
  }
  return `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
}

function backendLabel(target: string | null): string {
  if (!target) return 'unconfigured';
  try {
    const url = new URL(target);
    return `${url.origin}${url.pathname.replace(/\/+$/, '')}`;
  } catch {
    return 'invalid';
  }
}

function logProxyEvent(
  level: 'error' | 'warn',
  stage: string,
  request: NextRequest,
  target: string | null,
  id: string,
  detail: string,
): void {
  let publicPath = 'unknown';
  try {
    publicPath = new URL(request.url).pathname;
  } catch {
    publicPath = 'invalid';
  }
  const line = JSON.stringify({
    event: 'sentra_api_proxy',
    level,
    error_id: id,
    method: request.method,
    public_path: publicPath,
    backend: backendLabel(target),
    stage,
    detail: redact(detail).slice(0, 400),
  });
  if (level === 'warn') console.warn(line);
  else console.error(line);
}

function jsonError(status: number, error: string, id?: string): NextResponse {
  return NextResponse.json(
    {
      ok: false,
      error,
      ...(id ? { error_id: id } : {}),
    },
    { status, headers: { 'Cache-Control': 'no-store' } },
  );
}

/**
 * Resolves the backend origin for this request.
 *
 * Returns `null` when `SENTRA_API_URL` is missing in production, which the
 * caller turns into an actionable 500.
 */
function resolveBackend(): string | null {
  const configured = process.env.SENTRA_API_URL?.trim();
  if (configured) return configured.replace(/\/+$/, '');

  if (process.env.NODE_ENV === 'production') return null;

  return DEV_BACKEND;
}

function misconfigured(request: NextRequest): NextResponse {
  const id = errorId();
  logProxyEvent(
    'error',
    'missing-backend-url',
    request,
    null,
    id,
    'SENTRA_API_URL is not set',
  );
  return jsonError(
    500,
    'SENTRA_API_URL is not set. Configure the server-side backend origin.',
    id,
  );
}

function invalidPath(request: NextRequest): NextResponse {
  const id = errorId();
  logProxyEvent('error', 'invalid-path', request, null, id, 'Invalid API path');
  return jsonError(400, 'Invalid API path.', id);
}

function decodeSegments(path: string[] | undefined): string[] | null {
  const decoded: string[] = [];
  for (const raw of path ?? []) {
    let segment: string;
    try {
      segment = decodeURIComponent(raw);
    } catch {
      return null;
    }
    if (
      segment === '.' ||
      segment === '..' ||
      segment.includes('/') ||
      segment.includes('\\') ||
      segment.includes('\0')
    ) {
      return null;
    }
    decoded.push(segment);
  }
  return decoded;
}

function buildTarget(backend: string, segments: string[], search: string): string | null {
  try {
    const url = new URL(backend);
    if (url.protocol !== 'http:' && url.protocol !== 'https:') return null;
    if (url.username || url.password) return null;
    url.pathname = `/api/${segments.map((segment) => encodeURIComponent(segment)).join('/')}`;
    url.search = search;
    url.hash = '';
    return url.toString();
  } catch {
    return null;
  }
}

function isAgentIngestPath(segments: string[]): boolean {
  return segments[0] === 'v1' && (segments[1] === 'ingest' || segments[1] === 'devices');
}

async function proxy(request: NextRequest, path: string[] | undefined) {
  const segments = decodeSegments(path);
  if (!segments) return invalidPath(request);

  const backend = resolveBackend();
  if (!backend) return misconfigured(request);

  const target = buildTarget(backend, segments, request.nextUrl.search);
  if (!target) return invalidPath(request);

  const id = errorId();
  const isWrite = request.method !== 'GET' && request.method !== 'HEAD';
  const timeoutMs = isWrite ? WRITE_TIMEOUT_MS : READ_TIMEOUT_MS;

  const headers = new Headers({ Accept: 'application/json' });
  if (isAgentIngestPath(segments)) {
    const authorization = request.headers.get('authorization');
    if (authorization) headers.set('Authorization', authorization);
  }

  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);

  try {
    const init: RequestInit = {
      method: request.method,
      signal: controller.signal,
      cache: 'no-store',
      headers,
    };

    if (isWrite) {
      const raw = await request.text();
      init.body = raw && raw.length ? raw : '{}';
      headers.set('Content-Type', 'application/json');
    }

    const response = await fetch(target, init);
    const text = await response.text();
    const contentType = response.headers.get('content-type') ?? JSON_CONTENT_TYPE;
    let parsed: unknown = null;
    let validJson = false;
    try {
      parsed = JSON.parse(text);
      validJson = true;
    } catch {
      validJson = false;
    }

    if (!text.trim() || (validJson === false && !contentType.toLowerCase().includes('json'))) {
      const reason = !text.trim()
        ? `Backend returned an empty response (HTTP ${response.status})`
        : `Backend returned a non-JSON response (HTTP ${response.status})`;
      logProxyEvent('warn', 'invalid-upstream-payload', request, target, id, reason);
      if (response.status === 204 || response.status === 304) {
        return new NextResponse(null, {
          status: response.status,
          headers: { 'Cache-Control': 'no-store' },
        });
      }
      return jsonError(response.status, reason, id);
    }

    if (!validJson) {
      const reason = `Backend returned malformed JSON (HTTP ${response.status})`;
      logProxyEvent('warn', 'invalid-upstream-json', request, target, id, reason);
      return jsonError(response.status, reason, id);
    }

    if (!response.ok) {
      logProxyEvent(
        'warn',
        'upstream-error',
        request,
        target,
        id,
        `backend status ${response.status}`,
      );
    }

    return new NextResponse(JSON.stringify(parsed), {
      status: response.status,
      headers: {
        'Content-Type': contentType.toLowerCase().includes('json')
          ? contentType
          : JSON_CONTENT_TYPE,
        'Cache-Control': 'no-store',
      },
    });
  } catch (error) {
    const aborted = error instanceof Error && error.name === 'AbortError';
    const reason = aborted
      ? `Backend request timed out (HTTP 504)`
      : `Backend unavailable (HTTP 502)`;
    const detail = error instanceof Error ? `${error.name}: ${error.message}` : String(error);
    logProxyEvent('error', aborted ? 'timeout' : 'fetch-failed', request, target, id, detail);
    return jsonError(aborted ? 504 : 502, reason, id);
  } finally {
    clearTimeout(timer);
  }
}

type Context = { params: { path: string[] } };

export async function GET(request: NextRequest, context: Context) {
  return proxy(request, context.params.path ?? []);
}

export async function POST(request: NextRequest, context: Context) {
  return proxy(request, context.params.path ?? []);
}
