export interface NavItem {
  key: string;
  label: string;
  icon: string;
  to: string;
}

export interface NavGroup {
  title: string;
  items: NavItem[];
}

export function buildNavGroups(experiencePath?: string): NavGroup[] {
  return [
    {
      title: "工作台",
      items: [
        { key: "projects", label: "项目", icon: "projects", to: "/projects" },
        { key: "tasksets", label: "任务集", icon: "tasksets", to: "/tasksets" },
      ],
    },
    {
      title: "知识库",
      items: [
        { key: "experience", label: "经验库", icon: "experience", to: experiencePath || "/projects" },
      ],
    },
  ];
}
