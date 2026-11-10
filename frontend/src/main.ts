import { createApp } from "vue";
import { createPinia } from "pinia";
import { createVuestic } from "vuestic-ui";
import "vuestic-ui/css";

import App from "./App.vue";
import { router } from "./router";
import { vuesticConfig } from "./theme/vuestic";
import "./styles.css";

createApp(App).use(createPinia()).use(router).use(createVuestic({ config: vuesticConfig })).mount("#app");
