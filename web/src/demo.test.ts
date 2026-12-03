import { beforeEach, describe, expect, it, vi } from "vitest";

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

const json = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

let local: Storage;
let session: Storage;
beforeEach(() => {
  vi.resetModules();
  local = memoryStorage();
  session = memoryStorage();
  vi.stubGlobal("localStorage", local);
  vi.stubGlobal("sessionStorage", session);
});

async function load() {
  return { ...(await import("./demo")), ...(await import("./storage")), ...(await import("./api")) };
}

const env = (hash: string) => {
  const replaceState = vi.fn();
  return { loc: { hash, pathname: "/", search: "" } as Location, hist: { replaceState } as unknown as History, replaceState };
};

describe("parseDemoTicket", () => {
  it("reads #demo=<ticket> and nothing else", async () => {
    const { parseDemoTicket } = await load();
    expect(parseDemoTicket("#demo=abc.def")).toBe("abc.def");
    expect(parseDemoTicket("#/settings")).toBeNull();
    expect(parseDemoTicket("")).toBeNull();
    expect(parseDemoTicket("#demo=")).toBeNull();
  });
});

describe("redeemFromHash", () => {
  const info = { pass: "P1", ends_at: "2026-12-03T10:45:00+00:00", budget_usd: 1 };

  it("redeems and clears the hash", async () => {
    const { redeemFromHash } = await load();
    const e = env("#demo=tick");
    const fetchFn = vi.fn().mockResolvedValue(json(200, info));
    expect(await redeemFromHash(fetchFn, e.loc, e.hist)).toEqual(info);
    const [path, init] = fetchFn.mock.calls[0];
    expect(path).toBe("/api/demo/redeem");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body)).toEqual({ ticket: "tick" });
    expect(e.replaceState).toHaveBeenCalledWith(null, "", "/");
  });

  it("stores the pass in sessionStorage, not localStorage", async () => {
    const { redeemFromHash, getCode } = await load();
    const e = env("#demo=tick");
    await redeemFromHash(vi.fn().mockResolvedValue(json(200, info)), e.loc, e.hist);
    expect(session.length).toBe(1);
    expect(local.length).toBe(0);
    expect(getCode()).toBe("P1");
  });

  it("returns null without a hash", async () => {
    const { redeemFromHash } = await load();
    const e = env("");
    const fetchFn = vi.fn();
    expect(await redeemFromHash(fetchFn, e.loc, e.hist)).toBeNull();
    expect(fetchFn).not.toHaveBeenCalled();
  });

  it("maps 401 to the used-or-expired message", async () => {
    const { redeemFromHash, DemoRedeemError, REDEEM_FAILED } = await load();
    const e = env("#demo=tick");
    const p = redeemFromHash(vi.fn().mockResolvedValue(json(401, { error: "bad" })), e.loc, e.hist);
    await expect(p).rejects.toBeInstanceOf(DemoRedeemError);
    await expect(p).rejects.toThrow("This link was already used or has expired.");
    expect(REDEEM_FAILED).toBe("This link was already used or has expired.");
    expect(e.replaceState).toHaveBeenCalled();
  });
});

describe("storage and 410", () => {
  it("clearCode drops the sessionStorage pass too", async () => {
    const { setCode, getCode, clearCode } = await load();
    setCode("P", { session: true });
    clearCode();
    expect(session.length).toBe(0);
    expect(getCode()).toBeNull();
  });

  it("a 410 notifies the demo-ended listener and throws a 410 ApiError", async () => {
    const { request, onDemoEnded, ApiError } = await load();
    const seen = vi.fn();
    onDemoEnded(seen);
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json(410, { error: "This demo has ended." })));
    await expect(request("/api/x")).rejects.toBeInstanceOf(ApiError);
    expect(seen).toHaveBeenCalledTimes(1);
  });
});
