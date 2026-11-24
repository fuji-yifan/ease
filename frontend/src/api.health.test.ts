import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { getHealth } from "./api";

describe("health API", () => {
  beforeEach(() => {
    // api.ts uses window.setTimeout for read deadlines; the test env is node.
    vi.stubGlobal("window", {
      setTimeout: (fn: () => void, ms: number) => setTimeout(fn, ms),
      clearTimeout: (id: number) => clearTimeout(id),
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("returns backend status", async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      statusText: "OK",
      text: async () => JSON.stringify({ data: { status: "ok" } }),
    });
    vi.stubGlobal("fetch", fetchMock);
    await expect(getHealth()).resolves.toEqual({ status: "ok" });
    const [url] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/api/health");
  });

  it("propagates network failure so the shell can show the offline banner", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("fetch failed")));
    await expect(getHealth()).rejects.toThrow("fetch failed");
  });
});
