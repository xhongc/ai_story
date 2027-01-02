<template>
  <div class="candidate-comparison">
    <article
      v-for="(row, index) in remoteRows"
      :key="row.id"
    >
      <strong>{{ row.name || `镜头 ${index + 1}` }}</strong>
      <dl
        v-for="field in fields"
        :key="field.key"
      >
        <dt>{{ field.label }}</dt>
        <dd><span>本地草稿</span>{{ format(localRow(row.id)[field.key]) }}</dd>
        <dd><span>已保存版本</span>{{ format(row[field.key]) }}</dd>
      </dl>
    </article>
    <p v-if="localRows.some(row => !remoteRows.some(remote => remote.id === row.id))">
      本地另有条目，载入已保存版本前将保留草稿归档。
    </p>
  </div>
</template>
<script>
export default {
  name: 'CandidateComparison',
  props: { localRows: { type: Array, default: () => [] }, remoteRows: { type: Array, default: () => [] }, fields: { type: Array, required: true } },
  methods: {
    localRow(id) { return this.localRows.find(row => row.id === id) || {}; },
    format(value) { return Array.isArray(value) ? value.join('、') : typeof value === 'boolean' ? (value ? '是' : '否') : value == null ? '未填写' : String(value); },
  },
};
</script>
<style scoped>
.candidate-comparison { max-height: 320px; overflow: auto; }
article { padding: 10px 0; border-bottom: 1px solid #94a3b844; }
dl { display: grid; grid-template-columns: 100px 1fr 1fr; gap: 12px; font-size: 13px; }
dd { margin: 0; white-space: pre-wrap; } dd span { display: block; opacity: .65; font-size: 12px; }
</style>
