<template>
  <section class="capability-tags">
    <div class="capability-heading">
      <strong>支持的能力</strong>
      <span>{{ value === null ? '按名称自动识别' : '手动设置' }}</span>
      <button
        type="button"
        :disabled="disabled"
        @click="$emit('input', null)"
      >
        恢复自动识别
      </button>
    </div>
    <div class="capability-options">
      <label
        v-for="option in options"
        :key="option.value"
        :class="{ selected: selected.includes(option.value) }"
      >
        <input
          type="checkbox"
          :checked="selected.includes(option.value)"
          :disabled="disabled || loading"
          @change="toggle(option.value, $event.target.checked)"
        >
        {{ option.label }}
      </label>
    </div>
    <p>名称识别仅作能力提示，不代表接口已经测试通过。可按实际模型能力调整；节点会按标签筛选模型。</p>
    <p
      v-if="error"
      role="alert"
    >
      {{ error }}
    </p>
  </section>
</template>

<script>
import { modelProviderApi } from '@/api/models';

export default {
  name: 'ModelCapabilityTags',
  props: {
    value: { type: Array, default: null },
    modelName: { type: String, default: '' },
    providerType: { type: String, default: '' },
    legacyConfig: { type: Object, default: () => ({}) },
    disabled: Boolean,
  },
  data() { return { options: [], inferred: [], timer: null, generation: 0, loading: false, error: '' }; },
  computed: { selected() { return this.value === null ? this.inferred : this.value; } },
  watch: { modelName: 'schedule', providerType: 'schedule', 'legacyConfig.supports_vision': 'schedule', 'legacyConfig.supports_reference_images': 'schedule' },
  created() { this.load(); },
  beforeDestroy() { clearTimeout(this.timer); this.generation += 1; },
  methods: {
    schedule() { clearTimeout(this.timer); this.generation += 1; this.loading = true; this.timer = setTimeout(() => this.load(), 250); },
    async load() {
      const generation = ++this.generation;
      this.loading = true; this.error = '';
      try {
        const params = { model_name: this.modelName, provider_type: this.providerType };
        for (const key of ['supports_vision', 'supports_reference_images']) {
          if (typeof this.legacyConfig[key] === 'boolean') params[key] = String(this.legacyConfig[key]);
        }
        const result = await modelProviderApi.getCapabilityOptions(params);
        if (generation !== this.generation) return;
        this.options = result.options; this.inferred = result.inferred;
      } catch (e) { if (generation === this.generation) this.error = '能力选项加载失败，请刷新后重试。'; }
      finally { if (generation === this.generation) this.loading = false; }
    },
    toggle(tag, enabled) {
      const tags = new Set(this.selected);
      if (enabled) tags.add(tag); else tags.delete(tag);
      this.$emit('input', [...tags].sort());
    },
  },
};
</script>

<style scoped>
.capability-tags { margin: 18px 0; padding: 16px 0; border-top: 1px solid #94a3b844; }
.capability-heading, .capability-options { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
.capability-heading { margin-bottom: 12px; }
.capability-heading span, p { font-size: 12px; opacity: .75; }
.capability-options label { display: flex; gap: 6px; align-items: center; padding: 7px 12px; border: 1px solid #94a3b866; border-radius: 999px; cursor: pointer; }
.capability-options label.selected { border-color: #22b8cf; background: #22b8cf18; }
button { border: 1px solid #94a3b866; border-radius: 999px; background: transparent; color: inherit; padding: 6px 12px; cursor: pointer; }
</style>
