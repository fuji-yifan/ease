import { ref } from "vue";
import { useColors } from "vuestic-ui";

import { readPref, writePref } from "../utils/storage";

export type ThemeName = "light" | "dark";

const THEME_KEY = "ease.theme";
const LEGACY_THEME_KEY = "agentclinic.theme";

export function readStoredTheme(): ThemeName {
  return readPref(THEME_KEY, LEGACY_THEME_KEY) === "dark" ? "dark" : "light";
}

const theme = ref<ThemeName>(readStoredTheme());

function syncDocument(name: ThemeName) {
  document.documentElement.dataset.theme = name;
  document.documentElement.style.colorScheme = name;
}

export function useTheme() {
  const { applyPreset } = useColors();

  function applyTheme(name: ThemeName) {
    theme.value = name;
    writePref(THEME_KEY, name);
    syncDocument(name);
    applyPreset(name);
  }

  function initTheme() {
    syncDocument(theme.value);
    applyPreset(theme.value);
  }

  function toggleTheme() {
    applyTheme(theme.value === "dark" ? "light" : "dark");
  }

  return { theme, initTheme, applyTheme, toggleTheme };
}
