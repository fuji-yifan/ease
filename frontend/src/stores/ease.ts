import { defineStore } from "pinia";

import { listProjects } from "../api";
import type { Project } from "../types";
import { readPref, writePref } from "../utils/storage";

const TASKSET_KEY = "ease.taskset";
const LEGACY_TASKSET_KEY = "agentclinic.taskset";
const PROJECT_TASKSETS_KEY = "ease.projectTasksets";
const PROJECT_KEY = "ease.lastProject";
const LEGACY_PROJECT_KEY = "agentclinic.lastProject";

// The browser may be opened before the API is ready (start scripts launch both
// together). Retry the first load briefly instead of leaving the list empty
// until the user refreshes the page.
const LOAD_RETRY_DELAYS = [500, 1000, 2000, 3000, 4000];

let loadingProjects: Promise<void> | null = null;

async function fetchProjects(retries: number): Promise<Project[]> {
  for (let attempt = 0; ; attempt += 1) {
    try {
      return await listProjects();
    } catch (error) {
      if (attempt >= retries) throw error;
      await new Promise((resolve) => setTimeout(resolve, LOAD_RETRY_DELAYS[attempt] ?? 4000));
    }
  }
}

function readTasksetMap(): Record<string, string> {
  const raw = readPref(PROJECT_TASKSETS_KEY, PROJECT_TASKSETS_KEY);
  if (!raw) return {};
  try {
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? (parsed as Record<string, string>) : {};
  } catch {
    return {};
  }
}

export const useEaseStore = defineStore("ease", {
  state: () => ({
    projects: [] as Project[],
    loading: false,
    taskset: readPref(TASKSET_KEY, LEGACY_TASKSET_KEY) ?? "",
    tasksetByProject: readTasksetMap(),
    lastProjectId: readPref(PROJECT_KEY, LEGACY_PROJECT_KEY) ?? "",
  }),
  getters: {
    projectById: (state) => (id: string) => state.projects.find((item) => item.id === id),
  },
  actions: {
    async loadProjects(force = false) {
      if (!force && this.projects.length) return;
      if (loadingProjects) return loadingProjects;
      this.loading = true;
      const retries = this.projects.length ? 0 : LOAD_RETRY_DELAYS.length;
      loadingProjects = (async () => {
        try {
          this.projects = await fetchProjects(retries);
        } finally {
          this.loading = false;
          loadingProjects = null;
        }
      })();
      return loadingProjects;
    },
    rememberTaskset(path: string) {
      this.taskset = path;
      writePref(TASKSET_KEY, path);
    },
    rememberProjectTaskset(projectId: string, path: string) {
      if (!projectId) return;
      this.tasksetByProject = { ...this.tasksetByProject, [projectId]: path };
      writePref(PROJECT_TASKSETS_KEY, JSON.stringify(this.tasksetByProject));
      this.rememberTaskset(path);
    },
    tasksetFor(projectId: string) {
      return this.tasksetByProject[projectId] ?? "";
    },
    forgetTaskset(projectId: string, path: string) {
      if (this.tasksetByProject[projectId] === path) {
        const next = { ...this.tasksetByProject };
        delete next[projectId];
        this.tasksetByProject = next;
        writePref(PROJECT_TASKSETS_KEY, JSON.stringify(this.tasksetByProject));
      }
      if (this.taskset === path) {
        this.taskset = "";
        writePref(TASKSET_KEY, "");
      }
    },
    rememberProject(id: string) {
      if (!id) return;
      this.lastProjectId = id;
      writePref(PROJECT_KEY, id);
    },
    upsertProject(project: Project) {
      const index = this.projects.findIndex((item) => item.id === project.id);
      if (index >= 0) this.projects.splice(index, 1, project);
      else this.projects.unshift(project);
    },
  },
});
