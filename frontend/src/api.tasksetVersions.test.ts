import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  compareTasksetVersions,
  createRun,
  getTasksetVersion,
  listTasksetVersions,
} from "./api";

function mockJson(payload: unknown) {
  const fetchMock = vi.fn().mockResolvedValue({
    ok: true,
    status: 200,
    statusText: "OK",
    text: async () => JSON.stringify({ data: payload }),
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

function requestedUrl(fetchMock: ReturnType<typeof vi.fn>): string {
  const [url] = fetchMock.mock.calls[0] as [string, RequestInit];
  return url;
}

describe("taskset version API", () => {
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

  it("lists versions with encoded project and taskset names", async () => {
    const fetchMock = mockJson({ version_count: 0, versions: [] });

    await listTasksetVersions("project 1", "alpha set.jsonl");

    expect(requestedUrl(fetchMock)).toBe(
      "/api/projects/project%201/tasksets/alpha%20set.jsonl/versions",
    );
    expect(fetchMock.mock.calls[0][1]?.method ?? "GET").toBe("GET");
  });

  it("fetches a single snapshot", async () => {
    const fetchMock = mockJson({ id: "tv_1", tasks: [] });

    await getTasksetVersion("p1", "alpha.jsonl", "tv_1");

    expect(requestedUrl(fetchMock)).toBe(
      "/api/projects/p1/tasksets/alpha.jsonl/versions/tv_1",
    );
  });

  it("passes from/to as query parameters", async () => {
    const fetchMock = mockJson({ summary: {}, tasks: [] });

    await compareTasksetVersions("p1", "alpha.jsonl", { from: "tv_a", to: "current" });

    const url = requestedUrl(fetchMock);
    expect(url.startsWith("/api/projects/p1/tasksets/alpha.jsonl/versions/compare?")).toBe(true);
    const query = new URLSearchParams(url.split("?")[1]);
    expect(query.get("from")).toBe("tv_a");
    expect(query.get("to")).toBe("current");
  });

  it("sends taskset_version_id when creating a pinned run", async () => {
    const fetchMock = mockJson({ id: "run_1" });

    await createRun({ project_id: "p1", target: "online", taskset_version_id: "tv_1" });

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(init.method).toBe("POST");
    expect(JSON.parse(String(init.body))).toEqual({
      project_id: "p1",
      target: "online",
      taskset_version_id: "tv_1",
    });
  });
});
