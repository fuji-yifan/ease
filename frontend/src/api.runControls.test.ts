import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createRun, scanProjectSurfaces } from "./api";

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

function requestOf(fetchMock: ReturnType<typeof vi.fn>): [string, RequestInit] {
  return fetchMock.mock.calls[0] as [string, RequestInit];
}

describe("run controls API", () => {
  beforeEach(() => {
    vi.stubGlobal("window", {
      setTimeout: (fn: () => void, ms: number) => setTimeout(fn, ms),
      clearTimeout: (id: number) => clearTimeout(id),
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("scans project surfaces with an encoded project id", async () => {
    const fetchMock = mockJson({ files: [], surfaces: {}, anchor_count: 0 });

    await scanProjectSurfaces("project 1", { max_anchors: 100 });

    const [url, init] = requestOf(fetchMock);
    expect(url).toBe("/api/projects/project%201/scan");
    expect(init.method).toBe("POST");
    expect(JSON.parse(String(init.body))).toEqual({ max_anchors: 100 });
  });

  it("omits the scan body fields when no input is given", async () => {
    const fetchMock = mockJson({ files: [], surfaces: {}, anchor_count: 0 });

    await scanProjectSurfaces("p1");

    const [, init] = requestOf(fetchMock);
    expect(JSON.parse(String(init.body))).toEqual({});
  });

  it("sends the run budget when provided", async () => {
    const fetchMock = mockJson({ id: "run_1" });

    await createRun({
      project_id: "p1",
      target: "online",
      taskset: "sets/a.jsonl",
      budget: { max_tasks: 2, max_cost_usd: 0.5 },
    });

    const [, init] = requestOf(fetchMock);
    expect(JSON.parse(String(init.body))).toEqual({
      project_id: "p1",
      target: "online",
      taskset: "sets/a.jsonl",
      budget: { max_tasks: 2, max_cost_usd: 0.5 },
    });
  });

  it("keeps the legacy body when no budget is set", async () => {
    const fetchMock = mockJson({ id: "run_1" });

    await createRun({ project_id: "p1", target: "online", taskset: "sets/a.jsonl" });

    const [, init] = requestOf(fetchMock);
    const body = JSON.parse(String(init.body)) as Record<string, unknown>;
    expect(body).toEqual({ project_id: "p1", target: "online", taskset: "sets/a.jsonl" });
    expect("budget" in body).toBe(false);
  });
});
