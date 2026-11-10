<script setup lang="ts">
import { computed } from "vue";

const props = withDefaults(
  defineProps<{
    diff: string;
    maxHeight?: string;
  }>(),
  { maxHeight: "none" },
);

type LineKind = "meta" | "hunk" | "add" | "del" | "ctx";

const lines = computed(() =>
  props.diff.split("\n").map((text): { text: string; kind: LineKind } => {
    let kind: LineKind = "ctx";
    if (text.startsWith("@@")) kind = "hunk";
    else if (text.startsWith("+++") || text.startsWith("---")) kind = "meta";
    else if (text.startsWith("+")) kind = "add";
    else if (text.startsWith("-")) kind = "del";
    return { text, kind };
  }),
);
</script>

<template>
  <pre class="diff-block ease-diff" :style="{ maxHeight }">
    <span
      v-for="(line, index) in lines"
      :key="index"
      class="ease-diff__line"
      :class="`ease-diff__line--${line.kind}`"
    >{{ line.text || " " }}
</span>
  </pre>
</template>

<style scoped>
.ease-diff {
  padding: 12px 0;
}

.ease-diff__line {
  display: block;
  padding: 0 16px;
}

.ease-diff__line--meta {
  color: #9aa5b1;
}

.ease-diff__line--hunk {
  color: #7fb8e6;
  background: rgba(127, 184, 230, 0.1);
}

.ease-diff__line--add {
  color: #9fe0b5;
  background: rgba(62, 142, 95, 0.22);
}

.ease-diff__line--del {
  color: #ffb0a4;
  background: rgba(226, 84, 63, 0.2);
}
</style>
