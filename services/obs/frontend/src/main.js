import { createApp } from "vue";
import App from "./App.vue";
import UiIcon from "./UiIcon.vue";
import "@xyflow/vue/style.css";
import "./style.css";

createApp(App).component("ui-icon", UiIcon).mount("#app");
