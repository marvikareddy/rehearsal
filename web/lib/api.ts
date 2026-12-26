export class ApiError extends Error {
  constructor(readonly status: number, message: string) { super(message); }
}

export async function api<T>(path: string, body?: unknown): Promise<T> {
  let response: Response;
  try {
    response = await fetch(`/api${path}`, body === undefined ? {} : {
      method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body),
    });
  } catch {
    throw new ApiError(0, "Cannot reach the server. Check your connection and try again.");
  }
  if (response.status === 401 && !path.startsWith("/auth")) {
    window.location.assign(`/login?next=${encodeURIComponent(window.location.pathname)}`);
  }
  if (!response.ok) {
    const detail = (await response.json().catch(() => null))?.detail;
    throw new ApiError(response.status, typeof detail === "string" ? detail
      : Array.isArray(detail) ? detail.map((d) => `${d.loc?.at(-1)}: ${d.msg}`).join(". ")
      : `The server returned an error (${response.status}).`);
  }
  if (response.status === 204) return undefined as T;
  return response.headers.get("content-type")?.includes("json") ? response.json() : (response.text() as Promise<T>);
}

export function liveUrl(id: number, after: number): string {
  const base = process.env.NEXT_PUBLIC_WS_BASE
    ?? `${window.location.protocol === "https:" ? "wss" : "ws"}://${window.location.host}/api`;
  return `${base}/rehearsals/${id}/live?after=${after}`;
}
