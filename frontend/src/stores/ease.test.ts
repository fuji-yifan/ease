import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";

const listProjects = vi.fn();

vi.mock("../api", () => ({
  listProjects: (...args: unknown[]) => listProjects(...args),
}));

// The store keeps an in-flight promise at module scope, so each test needs a
// fresh module instance together with a fresh Pinia.
async function freshStore() {
  vi.resetModules();
  const { useEaseStore } = await import("./ease");
  setActivePinia(createPinia());
  return useEaseStore();
}

describe("ease store: loadProjects", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    listProjects.mockReset();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("retries a failing first load and recovers without a manual refresh", async () => {
    const store = await freshStore();
    listProjects
      .mockRejectedValueOnce(new TypeError("Failed to fetch"))
      .mockRejectedValueOnce(new TypeError("Failed to fetch"))
      .mockResolvedValueOnce([{ id: "project-1", name: "demo" }]);

    const pending = store.loadProjects();
    await vi.runAllTimersAsync();
    await pending;

    expect(listProjects).toHaveBeenCalledTimes(3);
    expect(store.projects).toHaveLength(1);
    expect(store.loading).toBe(false);
  });

  it("shares one in-flight request between concurrent callers", async () => {
    const store = await freshStore();
    let resolve!: (value: unknown) => void;
    listProjects.mockReturnValue(
      new Promise((done) => {
        resolve = done;
      }),
    );

    const first = store.loadProjects();
    const second = store.loadProjects();
    expect(listProjects).toHaveBeenCalledTimes(1);

    resolve([{ id: "project-1", name: "demo" }]);
    await Promise.all([first, second]);

    expect(store.projects).toHaveLength(1);
    expect(store.loading).toBe(false);
  });

  it("gives up after the retry budget and rejects", async () => {
    const store = await freshStore();
    listProjects.mockRejectedValue(new TypeError("Failed to fetch"));

    const pending = store.loadProjects();
    const failed = expect(pending).rejects.toThrow("Failed to fetch");
    await vi.runAllTimersAsync();
    await failed;

    expect(listProjects).toHaveBeenCalledTimes(6);
    expect(store.projects).toHaveLength(0);
    expect(store.loading).toBe(false);
  });
});
