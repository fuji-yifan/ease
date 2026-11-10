import { defineComponent, h, type Component } from "vue";
import { createIconsConfig, defineVuesticConfig } from "vuestic-ui";

import AppIcon from "../components/AppIcon.vue";
import { readStoredTheme } from "../composables/useTheme";

// Vuestic's built-in icon sets rely on the Material Icons font, which we do not load.
// Map the names used by Vuestic components onto our inline SVG icon set instead.
const ICON_NAMES: Record<string, string> = {
  expand_more: "chevron-down",
  expand_less: "chevron-up",
  keyboard_arrow_down: "chevron-down",
  keyboard_arrow_up: "chevron-up",
  arrow_drop_down: "chevron-down",
  arrow_drop_up: "chevron-up",
  chevron_right: "chevron-right",
  chevron_left: "arrow-left",
  first_page: "arrow-left",
  last_page: "chevron-right",
  close: "close",
  cancel: "close",
  clear: "close",
  highlight_off: "close",
  delete_outline: "close",
  add: "plus",
  remove: "minus",
  check: "check",
  check_circle: "check",
  warning: "alert",
  error: "alert",
  loop: "refresh",
  refresh: "refresh",
  calendar_today: "activity",
  swap_vert: "activity",
  "check-circle": "check",
  "arrow-right": "chevron-right",
  "arrow-down": "chevron-down",
  "arrow-up": "chevron-up",
  calendar: "activity",
  delete: "close",
  loading: "refresh",
  unsorted: "activity",
  "sort-asc": "chevron-down",
  "sort-desc": "chevron-down",
  "arrow-first": "arrow-left",
  "arrow-last": "chevron-right",
  plus: "plus",
  minus: "minus",
};

const iconComponents = new Map<string, Component>();

function iconComponent(name: string): Component {
  const resolved = ICON_NAMES[name] ?? ICON_NAMES[name.replace(/^mi-/, "")] ?? ICON_NAMES[name.replace(/^va-/, "")] ?? "alert";
  const cached = iconComponents.get(resolved);
  if (cached) return cached;
  const component = defineComponent({
    name: "ClinicVuesticIcon",
    setup: () => () => h(AppIcon, { name: resolved }),
  });
  iconComponents.set(resolved, component);
  return component;
}

const vuesticIcons = createIconsConfig({
  aliases: [
    {
      name: "{icon}",
      resolve: (segments) => ({ component: iconComponent(segments.icon ?? "") }),
    },
  ],
});

const light = {
  primary: "#242424",
  secondary: "#8c877c",
  success: "#3e8e5f",
  info: "#6b7a8f",
  danger: "#e2543f",
  warning: "#d99a00",
  backgroundPrimary: "#f2efe8",
  backgroundSecondary: "#ffffff",
  backgroundElement: "#f7f4ed",
  backgroundBorder: "#eae5da",
  textPrimary: "#1c1a16",
  textInverted: "#ffffff",
  shadow: "rgba(36, 31, 22, 0.12)",
  focus: "#f9c828",
  transparent: "rgba(0, 0, 0, 0)",
};

const dark = {
  primary: "#f9c828",
  secondary: "#a19a8b",
  success: "#7bcb98",
  info: "#a7b6c9",
  danger: "#ff8e7e",
  warning: "#f5c84a",
  backgroundPrimary: "#16130e",
  backgroundSecondary: "#211d16",
  backgroundElement: "#2a251c",
  backgroundBorder: "#373126",
  textPrimary: "#f5f0e5",
  textInverted: "#1c1a16",
  shadow: "rgba(0, 0, 0, 0.5)",
  focus: "#f9c828",
  transparent: "rgba(0, 0, 0, 0)",
};

export const vuesticConfig = defineVuesticConfig({
  colors: {
    // Vuestic returns presets[currentPresetName] verbatim, so both presets must be complete.
    presets: { light, dark },
    currentPresetName: readStoredTheme(),
  },
  icons: vuesticIcons,
  breakpoint: {
    enabled: true,
    bodyClass: true,
    thresholds: { xs: 0, sm: 320, md: 640, lg: 1024, xl: 1440 },
  },
});
