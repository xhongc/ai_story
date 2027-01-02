<template>
  <section class="remake-panel">
    <h3>{{ view === 'roles' ? '角色与项目资产' : view === 'generate' ? '批量生成 · 参考视频复刻' : '创作任务与剪辑' }}</h3>
    <p>先核对跨镜头角色，再生成统一参考图、逐镜画面和静音整片。会调用所选图片及视频模型；生成时长不同的片段将调整播放速度以匹配计划时长。</p>
    <p
      v-if="error"
      role="alert"
      class="error"
    >
      {{ error }}
    </p>
    <p
      v-if="notice"
      role="status"
    >
      {{ notice }}
    </p>
    <div v-show="view === 'roles'">
      <div class="controls">
        <button
          :disabled="busy || active || parentDirty || dirty || !!pending"
          @click="normalize"
        >
          {{ roles.characters.length ? '重新识别并归一角色' : '自动识别并归一角色' }}
        </button>
        <button
          :disabled="busy || active || !dirty || parentDirty"
          @click="saveRoles"
        >
          {{ pending && pending.kind === 'save' ? '重试原角色保存' : '保存角色状态' }}
        </button>
        <button
          :disabled="busy || active || !!pending"
          @click="reloadRoles"
        >
          读取最新角色状态
        </button>
      </div>
      <div
        v-if="remoteRoles"
        class="conflict"
      >
        <p>服务端角色状态已读取；本地草稿仍保留。核对后选择继续方式。</p>
        <candidate-comparison
          :local-rows="roles.characters"
          :remote-rows="remoteRoles.characters.characters || []"
          :fields="[{key:'name',label:'名称'},{key:'description',label:'外观'},{key:'replacement_description',label:'替换外观'},{key:'confirmed',label:'已确认'}]"
        />
        <button @click="resolveRoles(true)">
          已核对，保留本地角色并使用最新版本
        </button>
        <button @click="resolveRoles(false)">
          归档本地草稿，载入服务端角色
        </button>
      </div>
      <div
        v-for="(role, index) in roles.characters"
        :key="role.id"
        class="role-row"
      >
        <label>角色名称<input
          v-model="role.name"
          :disabled="locked"
          maxlength="5000"
          @input="changed"
        ></label>
        <label>统一外观描述<textarea
          v-model="role.description"
          :disabled="locked"
          maxlength="5000"
          @input="changed"
        /></label>
        <label>替换为（可选，生成时优先）<textarea
          v-model="role.replacement_description"
          :disabled="locked"
          maxlength="5000"
          @input="changed"
        /></label>
        <label>使用项目角色资产
          <select
            :value="role.asset_id || ''"
            :disabled="locked"
            @change="$set(role, 'asset_id', $event.target.value); changed()"
          >
            <option value="">按描述生成统一参考图</option>
            <option
              v-for="asset in characterAssets"
              :key="asset.id"
              :value="asset.id"
            >{{ asset.name }}</option>
          </select>
        </label>
        <label>出现镜头（可多选）
          <select
            v-model="role.shot_ids"
            multiple
            :disabled="locked"
            @change="changed"
          >
            <option
              v-for="(shot, shotIndex) in job.shots"
              :key="shot.id"
              :value="shot.id"
            >镜头 {{ shotIndex + 1 }} · {{ Number(shot.start_seconds).toFixed(2) }} 秒</option>
          </select>
        </label>
        <p
          v-for="(uncertainty, u) in role.uncertainties"
          :key="u"
        >
          待核对：{{ uncertainty }}
        </p>
        <div class="controls">
          <label><input
            v-model="role.confirmed"
            type="checkbox"
            :disabled="locked"
            @change="changed"
          >已确认该角色和镜头关联</label>
          <button
            :disabled="locked || index === 0"
            @click="mergeRole(index)"
          >
            合并到上一角色
          </button>
          <button
            :disabled="locked"
            @click="removeRole(index)"
          >
            移除此候选
          </button>
        </div>
      </div>
      <div class="controls">
        <button
          :disabled="locked || !job.shots.length"
          @click="addRole"
        >
          补充角色
        </button>
        <label><input
          v-model="roles.reviewed"
          type="checkbox"
          :disabled="locked"
          @change="changed"
        >已核对全部角色（无角色视频也请确认）</label>
      </div>
      <button
        :disabled="dirty || locked || !roles.reviewed"
        @click="$emit('navigate', 'generate')"
      >
        继续：批量生成
      </button>
    </div>
    <div v-show="view === 'generate'">
      <div class="controls">
        <label>图片模型<select
          v-model="imageProvider"
          :disabled="locked"
        ><option value="">选择支持参考图的模型</option><option
          v-for="item in providers.images"
          :key="item.id"
          :value="item.id"
        >{{ item.name }}</option></select></label>
        <label>视频模型<select
          v-model="videoProvider"
          :disabled="locked"
          @change="clipDuration = 0"
        ><option value="">选择无声视频模型</option><option
          v-for="item in providers.videos"
          :key="item.id"
          :value="item.id"
        >{{ item.name }}</option></select></label>
        <label>每镜生成时长<select
          v-model.number="clipDuration"
          :disabled="locked"
        ><option :value="0">选择时长</option><option
          v-for="seconds in durations"
          :key="seconds"
          :value="seconds"
        >{{ seconds }} 秒</option></select></label>
      </div>
      <label>整体风格（可选）<textarea
        v-model="style"
        :disabled="locked"
        maxlength="5000"
      /></label>
      <p v-if="!providers.images.length || !providers.videos.length">
        请管理员配置支持角色参考图的图片模型，以及支持关闭音轨的火山方舟视频模型和可用时长。
      </p>
      <label><input
        v-model="confirmedGeneration"
        type="checkbox"
        :disabled="locked"
      >确认调用模型生成全部镜头及角色参考图，可能产生费用；仅生成静音画面。</label>
      <div class="controls">
        <button
          :disabled="busy || active || parentDirty || dirty || !roles.reviewed || !imageProvider || !videoProvider || !clipDuration || !confirmedGeneration || !!pending"
          @click="startRemake"
        >
          一键复刻并合成为整片
        </button>
        <button
          v-if="pending && pending.kind !== 'save'"
          :disabled="busy"
          @click="retryPending"
        >
          重试原任务提交
        </button>
      </div>
    </div>
    <div v-show="view === 'tasks'">
      <p v-if="!runs.length">
        暂无创作任务，完成角色确认后可批量生成。
      </p>
      <div class="controls">
        <button
          :disabled="busy"
          @click="poll"
        >
          刷新任务
        </button>
        <select
          v-model="editorId"
          aria-label="送入剪辑的画布"
          :disabled="busy || !!timelinePending"
        >
          <option value="">
            选择项目中的剪辑画布
          </option>
          <option
            v-for="editor in editorTargets"
            :key="editor.id"
            :value="editor.id"
          >
            {{ editor.name }}
          </option>
        </select>
      </div>
      <p v-if="editorReceipt">
        {{ editorReceipt.message }} <a :href="`/studio/#editor=${encodeURIComponent(editorReceipt.canvas_id)}`">进入剪辑器继续编辑与导出</a>
      </p>
      <div
        v-for="run in runs"
        :key="run.id"
        class="run-row"
      >
        <strong>{{ run.kind === 'characters' ? '角色归一' : '整片复刻' }} · {{ statusLabel(run.status) }}</strong>
        <p>{{ phaseLabel(run.phase) }} · 已保存 {{ Object.keys(run.progress.outputs || {}).length }} 项产物</p>
        <p
          v-if="run.error"
          class="error"
        >
          {{ run.error }}
        </p>
        <p v-if="run.status === 'needs_review'">
          有模型调用结果不确定，请在模型调用记录中核对；不会自动重复生成。
        </p>
        <div class="controls">
          <button
            v-if="['queued', 'running'].includes(run.status)"
            :disabled="busy"
            @click="control(run, 'cancel')"
          >
            停止后续生成
          </button>
          <button
            v-if="['queued', 'running'].includes(run.status)"
            :disabled="busy"
            @click="control(run, 'recover')"
          >
            核对长时间无进度任务
          </button>
          <button
            v-if="['failed', 'cancelled'].includes(run.status) && !run.progress.inflight"
            :disabled="busy || active"
            @click="control(run, 'resume')"
          >
            继续任务（保留已有产物）
          </button>
          <button
            v-if="run.status === 'completed' && run.progress.film"
            :disabled="busy"
            @click="download(run)"
          >
            下载静音成片
          </button>
          <button
            v-if="run.status === 'completed' && run.progress.film"
            :disabled="busy"
            @click="preview(run)"
          >
            预览成片
          </button>
        </div>
        <button
          v-if="run.kind === 'remake' && run.status === 'completed'"
          :disabled="busy || !editorId"
          @click="sendToEditor(run)"
        >
          {{ timelinePending ? '重试原剪辑导入' : '送入剪辑时间线' }}
        </button>
        <details v-if="Object.keys(run.progress.outputs || {}).length">
          <summary>查看已保存的角色参考图与镜头产物</summary>
          <div class="controls">
            <button
              v-for="(output, outputKey) in run.progress.outputs"
              :key="outputKey"
              :disabled="busy"
              @click="previewOutput(run, output)"
            >
              {{ outputKey.split(':')[0] === 'character' ? '角色参考图' : outputKey.split(':')[0] === 'image' ? '镜头图片' : '镜头视频' }} · {{ output.file.slice(-12) }}
            </button>
          </div>
        </details>
      </div>
      <img
        v-if="previewUrl && previewKind === 'image'"
        :src="previewUrl"
        alt="复刻生成图片"
        class="film-preview"
      >
      <video
        v-if="previewUrl && previewKind === 'video'"
        :src="previewUrl"
        controls
        playsinline
        class="film-preview"
      />
    </div>
  </section>
</template>

<script>
import CandidateComparison from './CandidateComparison.vue';
import api from '@/api/videoAnalysis';

const uuid = () => {
  const bytes = window.crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 15) | 64; bytes[8] = (bytes[8] & 63) | 128;
  const hex = Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('');
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
};
const clone = (v) => JSON.parse(JSON.stringify(v));

export default {
  name: 'VideoRemakePanel',
  components: { CandidateComparison },
  props: { projectId: { type: String, required: true }, job: { type: Object, required: true }, parentDirty: Boolean, view: { type: String, default: 'roles' } },
  data() {
    return { characterAssets: [], editorTargets: [], editorId: '', timelinePending: null, editorReceipt: null, roles: { characters: [], reviewed: false }, baseRevision: '', busy: false, dirty: false,
      pending: null, error: '', notice: '', runs: [], providers: { images: [], videos: [] },
      imageProvider: '', videoProvider: '', clipDuration: 0, style: '', confirmedGeneration: false,
      timer: null, disposed: false, previewUrl: '', previewKind: 'video', remoteRoles: null };
  },
  computed: {
    active() { return this.runs.some(r => ['queued', 'running'].includes(r.status)); },
    locked() { return this.busy || this.active || !!this.pending; },
    durations() { return (this.providers.videos.find(p => p.id === this.videoProvider) || {}).durations || []; },
    draftKey() { return `video-roles-draft:${this.projectId}:${this.job.id}`; },
  },
  watch: {
    'job.revision'() {
      if (!this.dirty && !this.pending) this.loadRoles(this.job);
    },
  },
  async created() {
    this.loadRoles(this.job);
    try {
      this.timelinePending = JSON.parse(sessionStorage.getItem(`${this.draftKey}:timeline`) || 'null');
      if (this.timelinePending) this.editorId = this.timelinePending.canvas_id;
      const draft = JSON.parse(sessionStorage.getItem(this.draftKey) || 'null');
      if (draft) { this.roles = draft.roles; this.baseRevision = draft.baseRevision; this.pending = draft.pending; this.dirty = true; this.notice = '已恢复角色草稿。'; }
      [this.providers, this.characterAssets, this.editorTargets] = await Promise.all([api.remakeProviders(this.projectId), api.characterAssets(this.projectId), api.editors(this.projectId)]);
      await this.poll();
    } catch (e) { this.showError(e); }
  },
  mounted() { window.addEventListener('beforeunload', this.beforeUnload); },
  beforeDestroy() { this.disposed = true; clearTimeout(this.timer); if (this.previewUrl) URL.revokeObjectURL(this.previewUrl); window.removeEventListener('beforeunload', this.beforeUnload); },
  methods: {
    hasUnsavedChanges() { return Boolean(this.dirty || this.pending || this.timelinePending); },
    loadRoles(job) { this.roles = clone(job.characters.characters ? job.characters : { characters: [], reviewed: false }); this.baseRevision = job.revision; },
    beforeUnload(e) { if (this.dirty || this.pending) { e.preventDefault(); e.returnValue = ''; } },
    showError(e) { this.error = e.response ? JSON.stringify(e.response.data) : '请求未确认，请保留草稿并重试原请求。'; },
    changed() { this.dirty = true; this.persist(); },
    persist() {
      try { sessionStorage.setItem(this.draftKey, JSON.stringify({ roles: this.roles, baseRevision: this.baseRevision, pending: this.pending })); }
      catch (e) { this.notice = '无法保存浏览器恢复草稿，请先保存角色状态再离开。'; }
    },
    addRole() { this.roles.characters.push({ id: uuid(), name: '新角色', description: '', replacement_description: '', shot_ids: [this.job.shots[0].id], confirmed: false, uncertainties: [] }); this.changed(); },
    removeRole(index) { this.roles.characters.splice(index, 1); this.changed(); },
    mergeRole(index) {
      const previous = this.roles.characters[index - 1], current = this.roles.characters[index];
      previous.shot_ids = [...new Set([...previous.shot_ids, ...current.shot_ids])];
      previous.uncertainties = [...new Set([...previous.uncertainties, ...current.uncertainties])];
      previous.confirmed = false; this.roles.characters.splice(index, 1); this.roles.reviewed = false; this.changed();
    },
    async reloadRoles() {
      this.busy = true;
      try {
        const latest = await api.read(this.projectId, this.job.id);
        if (this.dirty) this.remoteRoles = latest;
        else { this.loadRoles(latest); this.$emit('changed'); }
      } catch (e) { this.showError(e); } finally { this.busy = false; }
    },
    resolveRoles(keep) {
      try { sessionStorage.setItem(`${this.draftKey}:archive:${Date.now()}`, JSON.stringify(this.roles)); }
      catch (e) { this.error = '归档失败，请先复制草稿。'; return; }
      if (keep) { this.baseRevision = this.remoteRoles.revision; this.persist(); }
      else { this.loadRoles(this.remoteRoles); this.dirty = false; sessionStorage.removeItem(this.draftKey); }
      this.remoteRoles = null; this.error = '';
    },
    async saveRoles() {
      if (!this.pending) this.pending = { kind: 'save', payload: { schema_version: 1, request_id: uuid(), base_revision: this.baseRevision, document: clone(this.roles) } };
      await this.retryPending();
    },
    async normalize() {
      this.pending = { kind: 'characters', payload: { kind: 'characters', request_id: uuid(), base_revision: this.job.revision } };
      await this.retryPending();
    },
    async startRemake() {
      this.pending = { kind: 'remake', payload: { kind: 'remake', request_id: uuid(), base_revision: this.job.revision,
        storyboard_revision: this.job.storyboard_revision, confirm_generation: true,
        image_provider_id: this.imageProvider, video_provider_id: this.videoProvider,
        clip_duration_seconds: this.clipDuration, style: this.style } };
      await this.retryPending();
    },
    async retryPending() {
      this.busy = true; this.error = ''; this.persist();
      try {
        if (this.pending.kind === 'save') {
          const result = await api.characters(this.projectId, this.job.id, this.pending.payload);
          this.loadRoles(result); this.notice = '角色状态已保存，尚未生成媒体。';
        } else { await api.submitRun(this.projectId, this.job.id, this.pending.payload); this.$emit('navigate', 'tasks'); }
        this.pending = null; this.dirty = false; sessionStorage.removeItem(this.draftKey);
        this.$emit('changed'); await this.poll();
      } catch (e) {
        if (e.response && [400, 404, 409].includes(e.response.status)) { this.pending = null; this.persist(); }
        this.showError(e);
      } finally { this.busy = false; }
    },
    async poll() {
      clearTimeout(this.timer);
      const previous = this.runs;
      try {
        const result = await api.runs(this.projectId, this.job.id);
        if (this.disposed) return;
        this.runs = result;
        if (result.some(r => r.kind === 'characters' && r.status === 'completed' && !previous.some(p => p.id === r.id && p.status === 'completed'))) this.$emit('changed');
        if (this.active) this.timer = setTimeout(() => this.poll(), 3000);
      } catch (e) { this.showError(e); }
    },
    async control(run, action) {
      this.busy = true;
      try { await api.controlRun(this.projectId, this.job.id, run.id, action); await this.poll(); }
      catch (e) { this.showError(e); } finally { this.busy = false; }
    },
    async sendToEditor(run) {
      this.busy = true; this.error = '';
      try {
        if (!this.timelinePending) {
          this.editorTargets = await api.editors(this.projectId);
          const target = this.editorTargets.find(e => e.id === this.editorId);
          if (!target) throw new Error('剪辑画布已不可访问');
          this.timelinePending = { runId: run.id, request_id: uuid(), canvas_id: target.id, base_revision: target.revision };
          sessionStorage.setItem(`${this.draftKey}:timeline`, JSON.stringify(this.timelinePending));
        }
        if (this.timelinePending.runId !== run.id) { this.error = '请先重试原任务的剪辑导入。'; return; }
        this.editorReceipt = await api.timeline(this.projectId, this.job.id, run.id, this.timelinePending);
        this.timelinePending = null; sessionStorage.removeItem(`${this.draftKey}:timeline`);
      } catch (e) {
        if (e.response && [400,404,409].includes(e.response.status)) { this.timelinePending = null; sessionStorage.removeItem(`${this.draftKey}:timeline`); }
        this.showError(e);
      } finally { this.busy = false; }
    },
    async download(run) {
      this.busy = true;
      try {
        const blob = await api.runMedia(this.projectId, this.job.id, run.id, run.progress.film.file, true);
        const url = URL.createObjectURL(blob), link = document.createElement('a');
        link.href = url; link.download = 'remake.mp4'; link.click(); setTimeout(() => URL.revokeObjectURL(url), 30000);
      } catch (e) { this.showError(e); } finally { this.busy = false; }
    },
    async preview(run) {
      this.busy = true;
      try {
        const blob = await api.runMedia(this.projectId, this.job.id, run.id, run.progress.film.file);
        if (this.previewUrl) URL.revokeObjectURL(this.previewUrl);
        this.previewKind = 'video';
        this.previewUrl = URL.createObjectURL(blob);
      } catch (e) { this.showError(e); } finally { this.busy = false; }
    },
    async previewOutput(run, output) {
      this.busy = true;
      try {
        const blob = await api.runMedia(this.projectId, this.job.id, run.id, output.file);
        if (this.previewUrl) URL.revokeObjectURL(this.previewUrl);
        this.previewKind = output.file.endsWith('.png') ? 'image' : 'video';
        this.previewUrl = URL.createObjectURL(blob);
      } catch (e) { this.showError(e); } finally { this.busy = false; }
    },
    statusLabel(s) { return ({ queued: '排队中', running: '执行中', completed: '已完成', failed: '失败', needs_review: '结果待核对', cancelled: '已停止' })[s] || s; },
    phaseLabel(s) { return ({ queued: '等待执行', characters: '跨镜头角色识别', character_images: '统一角色参考图', shot_images: '镜头图片', shot_videos: '镜头视频', rendering: '合成为整片', rendered: '已渲染静音成片' })[s] || s; },
  },
};
</script>

<style scoped>
.remake-panel { margin-top: 20px; border-top: 1px solid #cad5e2; padding-top: 18px; }
.controls { display: flex; flex-wrap: wrap; gap: 12px; align-items: center; margin: 12px 0; }
.role-row, .run-row { padding: 12px 0; border-bottom: 1px solid #cad5e2; }
label { display: block; margin: 8px 0; font-size: 13px; }
textarea { display: block; width: 100%; box-sizing: border-box; min-height: 60px; }
input, textarea, select { color: inherit; background: transparent; border: 1px solid #94a7bd; border-radius: 8px; padding: 8px; }
select[multiple] { min-width: 230px; min-height: 80px; display: block; }
button { border: 1px solid #cdd7e2; border-radius: 999px; padding: 8px 15px; background: #fff; color: #253047; cursor: pointer; transition: all .2s; }
button:hover:not(:disabled) { border-color: #22b8cf; box-shadow: 0 4px 14px #22b8cf24; transform: translateY(-2px); }
button:disabled { opacity: .5; cursor: default; }
.error { color: #bd3446; }
p, pre { font-size: 13px; white-space: pre-wrap; }
.film-preview { max-width: 100%; max-height: 480px; }
.layout-shell.theme-dark button, .layout-shell.theme-dark select option { background: #202d40; color: #e2e8f0; border-color: #45556b; }
</style>
