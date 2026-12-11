let lastBackendVersion: string | null = null;

export function getBackendVersion(): string | null {
  return lastBackendVersion;
}

export async function apiFetch<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    credentials: "same-origin",
    ...init,
  });
  const versionHeader = response.headers.get("X-App-Version");
  if (versionHeader) lastBackendVersion = versionHeader;
  if (!response.ok) {
    let body: any = null;
    try {
      body = await response.json();
    } catch {
      body = null;
    }
    const error = body?.error ?? { code: "http_error", message: `HTTP ${response.status}` };
    throw Object.assign(new Error(error.message), { status: response.status, code: error.code, details: error.details });
  }
  return response.json() as Promise<T>;
}

export const api = {
  get: <T>(path: string) => apiFetch<T>(path),
  post: <T>(path: string, body?: unknown) => apiFetch<T>(path, { method: "POST", body: JSON.stringify(body ?? {}) }),
  put: <T>(path: string, body?: unknown) => apiFetch<T>(path, { method: "PUT", body: JSON.stringify(body ?? {}) }),
  del: <T>(path: string) => apiFetch<T>(path, { method: "DELETE" }),
};
