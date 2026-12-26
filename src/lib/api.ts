const token = document.querySelector<HTMLMetaElement>('meta[name="db-token"]')?.content ?? "";

/** fetch() for our own backend: adds the key that proves the call came from this window. */
export async function apiFetch(path: string, init: RequestInit = {}): Promise<Response> {
  const headers = new Headers(init.headers);
  headers.set("X-DarkBooster-Token", token);
  const res = await fetch(path, { ...init, headers });
  if (res.status === 403) {
    // The app restarted and the key changed. Load the page again, at most once per minute.
    const last = Number(sessionStorage.getItem("db-reload") ?? 0);
    if (Date.now() - last > 60_000) {
      sessionStorage.setItem("db-reload", String(Date.now()));
      location.reload();
    }
  }
  return res;
}
