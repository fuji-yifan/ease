import { createRouter, createWebHashHistory } from "vue-router";

import ProjectsView from "./views/ProjectsView.vue";
import ProjectView from "./views/ProjectView.vue";
import TasksetView from "./views/TasksetView.vue";
import RunView from "./views/RunView.vue";
import SuggestionsView from "./views/SuggestionsView.vue";
import ExperienceView from "./views/ExperienceView.vue";
import ChangesView from "./views/ChangesView.vue";

export const router = createRouter({
  history: createWebHashHistory(),
  routes: [
    { path: "/", redirect: "/projects" },
    {
      path: "/projects",
      name: "projects",
      component: ProjectsView,
      meta: { title: "项目", nav: "projects" },
    },
    {
      path: "/projects/:id",
      name: "project",
      component: ProjectView,
      props: true,
      meta: { title: "项目详情", nav: "projects" },
    },
    {
      path: "/projects/:id/experience",
      redirect: (to) => ({ path: "/experience", query: { project_id: String(to.params.id) } }),
    },
    {
      path: "/experience",
      name: "experience",
      component: ExperienceView,
      meta: { title: "经验库", nav: "experience" },
    },
    {
      path: "/projects/:id/changes",
      name: "changes",
      component: ChangesView,
      props: true,
      meta: { title: "变更记录", nav: "projects" },
    },
    {
      path: "/tasksets",
      name: "tasksets",
      component: TasksetView,
      meta: { title: "任务集", nav: "tasksets" },
    },
    {
      path: "/runs/:id",
      name: "run",
      component: RunView,
      props: true,
      meta: { title: "评测运行", nav: "projects" },
    },
    {
      path: "/runs/:id/suggestions",
      name: "suggestions",
      component: SuggestionsView,
      props: true,
      meta: { title: "建议中心", nav: "projects" },
    },
    { path: "/:pathMatch(.*)*", redirect: "/projects" },
  ],
});

router.afterEach((to) => {
  const title = to.meta.title as string | undefined;
  document.title = title ? `${title} · EASE` : "EASE";
});
