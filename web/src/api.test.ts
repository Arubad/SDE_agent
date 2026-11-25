import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

function jsonResponse(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function memoryStorage(): Storage {
  const data = new Map<string, string>();
  return {
    get length() {
      return data.size;
    },
    clear: () => data.clear(),
    getItem: (k) => data.get(k) ?? null,
    key: (i) => [...data.keys()][i] ?? null,
    removeItem: (k) => void data.delete(k),
    setItem: (k, v) => void data.set(k, String(v)),
  };
}

// Fresh modules per test so the in-memory fallback in storage.ts starts empty.
async function load() {
  vi.resetModules();
  const api = await import("./api");
  const storage = await import("./storage");
  return { ...api, ...storage };
}

let fetchMock: ReturnType<typeof vi.fn>;

beforeEach(() => {
  fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  vi.stubGlobal("localStorage", memoryStorage());
});

afterEach(() => {
  vi.unstubAllGlobals();
});

function sentHeaders(call = 0): Headers {
  const init = fetchMock.mock.calls[call][1] as RequestInit;
  return new Headers(init.headers);
}

describe("api", () => {
  it("sends access code when stored", async () => {
    const { listRoadmaps, setCode } = await load();
    setCode("secret-1");
    fetchMock.mockResolvedValue(jsonResponse(200, []));

    await listRoadmaps();

    expect(fetchMock.mock.calls[0][0]).toBe("/api/roadmaps");
    expect(sentHeaders().get("X-Access-Code")).toBe("secret-1");
  });

  it("omits access code when none is stored", async () => {
    const { listRoadmaps } = await load();
    fetchMock.mockResolvedValue(jsonResponse(200, []));

    await listRoadmaps();

    expect(sentHeaders().has("X-Access-Code")).toBe(false);
  });

  it("throws ApiError with server message on 409", async () => {
    const { ApiError, createRoadmap } = await load();
    fetchMock.mockResolvedValue(
      jsonResponse(409, { error: "A roadmap with slug 'my-roadmap' already exists" }),
    );

    const err = await createRoadmap({ slug: "my-roadmap", title: "My Roadmap", source_text: "x" }).catch(
      (e: unknown) => e,
    );

    expect(err).toBeInstanceOf(ApiError);
    expect((err as InstanceType<typeof ApiError>).status).toBe(409);
    expect((err as Error).message).toBe("A roadmap with slug 'my-roadmap' already exists");
    const init = fetchMock.mock.calls[0][1] as RequestInit;
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body as string)).toEqual({
      slug: "my-roadmap",
      title: "My Roadmap",
      source_text: "x",
    });
  });

  it("gives a readable message for FastAPI's detail-shaped 422", async () => {
    const { ApiError, createRoadmap } = await load();
    fetchMock.mockResolvedValue(
      jsonResponse(422, { detail: [{ loc: ["body", "title"], msg: "Field required", type: "missing" }] }),
    );

    const err = await createRoadmap({ slug: "a", title: "", source_text: "" }).catch((e: unknown) => e);

    expect(err).toBeInstanceOf(ApiError);
    expect((err as Error).message).toBe("Some required fields are missing or invalid.");
  });

  it("works when localStorage throws", async () => {
    Object.defineProperty(globalThis, "localStorage", {
      configurable: true,
      get() {
        throw new DOMException("denied", "SecurityError");
      },
    });
    const { getCode, listRoadmaps, setCode } = await load();

    expect(getCode()).toBeNull();
    setCode("memory-code");
    expect(getCode()).toBe("memory-code");

    fetchMock.mockResolvedValue(jsonResponse(200, []));
    await expect(listRoadmaps()).resolves.toEqual([]);
    expect(sentHeaders().get("X-Access-Code")).toBe("memory-code");
  });

  it("clears the stored code on a 401", async () => {
    const { getCode, listRoadmaps, setCode } = await load();
    setCode("stale-code");
    fetchMock.mockResolvedValue(jsonResponse(401, { error: "Passcode required" }));

    await expect(listRoadmaps()).rejects.toMatchObject({ status: 401 });

    expect(getCode()).toBeNull();
    expect(localStorage.length).toBe(0);
  });

  it("stores a candidate code only after a successful response", async () => {
    const { getCode, listRoadmaps } = await load();
    let respond!: (r: Response) => void;
    fetchMock.mockReturnValue(new Promise<Response>((resolve) => (respond = resolve)));

    const pending = listRoadmaps("candidate");
    expect(sentHeaders().get("X-Access-Code")).toBe("candidate");
    expect(getCode()).toBeNull();

    respond(jsonResponse(200, []));
    await pending;
    expect(getCode()).toBe("candidate");
  });

  it("does not store a candidate code the server rejects", async () => {
    const { getCode, listRoadmaps } = await load();
    fetchMock.mockResolvedValue(jsonResponse(401, { error: "Passcode required" }));

    await expect(listRoadmaps("wrong")).rejects.toMatchObject({ status: 401 });

    expect(getCode()).toBeNull();
  });

  it("setServerEnabled sends PUT with the access code", async () => {
    const { setServerEnabled, setCode } = await load();
    setCode("pw");
    const health = { name: "web", state: "disabled", enabled: false };
    fetchMock.mockResolvedValue(jsonResponse(200, health));

    await expect(setServerEnabled("web", false)).resolves.toEqual(health);

    const [path, init] = fetchMock.mock.calls[0];
    expect(path).toBe("/api/mcp/servers/web");
    expect(init.method).toBe("PUT");
    expect(init.body).toBe(JSON.stringify({ enabled: false }));
    expect(sentHeaders().get("X-Access-Code")).toBe("pw");
  });

  it("checkServer POSTs and listServers GETs, encoding the name", async () => {
    const { checkServer, listServers } = await load();
    fetchMock.mockResolvedValue(jsonResponse(200, []));
    await listServers();
    expect(fetchMock.mock.calls[0][0]).toBe("/api/mcp/servers");
    await checkServer("a b");
    expect(fetchMock.mock.calls[1][0]).toBe("/api/mcp/servers/a%20b/check");
    expect(fetchMock.mock.calls[1][1].method).toBe("POST");
  });
});

describe("downloadFile", () => {
  afterEach(() => vi.unstubAllGlobals());

  function stubDom() {
    const a = { href: "", download: "", click: vi.fn(), remove: vi.fn() };
    vi.stubGlobal("document", { createElement: vi.fn(() => a), body: { appendChild: vi.fn() } });
    vi.stubGlobal("URL", { createObjectURL: vi.fn(() => "blob:x"), revokeObjectURL: vi.fn() });
    return a;
  }

  it("fetches with the access code and saves the blob under the given name", async () => {
    const { downloadFile, setCode } = await load();
    setCode("abc");
    const fetchMock = vi.fn().mockResolvedValue(new Response("x", { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);
    const a = stubDom();
    await downloadFile("/api/f", "f.txt");
    expect(new Headers(fetchMock.mock.calls[0][1].headers).get("X-Access-Code")).toBe("abc");
    expect(a.download).toBe("f.txt");
    expect(a.click).toHaveBeenCalled();
  });

  it("throws ApiError carrying the JSON error message", async () => {
    const { downloadFile, ApiError } = await load();
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(jsonResponse(404, { error: "No active study plan yet." })));
    await expect(downloadFile("/api/f", "f")).rejects.toMatchObject({ status: 404, message: "No active study plan yet." });
    await expect(downloadFile("/api/f", "f")).rejects.toBeInstanceOf(ApiError);
  });

  it("falls back to a generic message on a non-JSON error", async () => {
    const { downloadFile } = await load();
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("boom", { status: 500 })));
    await expect(downloadFile("/api/f", "f")).rejects.toMatchObject({ status: 500, message: "Request failed (HTTP 500)." });
  });
});
