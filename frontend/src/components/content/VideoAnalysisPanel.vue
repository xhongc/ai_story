<template>
  <section class="video-analysis">
    <div
      v-if="opened"
      class="analysis-panel"
    >
      <header>
        <h2>从参考视频创建分镜</h2>
        <p>上传不超过 3 分钟、500 MB 的视频，拆镜后逐镜解读，再追加为可编辑分镜。图片和视频需另行生成。</p>
      </header>
      <nav
        v-if="job && !running"
        class="analysis-controls"
        aria-label="参考视频创作步骤"
      >
        <button
          v-for="item in steps"
          :key="item.id"
          class="analysis-button"
          :aria-current="step === item.id ? 'step' : null"
          @click="step = item.id"
        >
          {{ item.label }}
        </button>
      </nav>
      <div
        v-show="step === 'shots'"
        class="analysis-controls"
      >
        <input
          type="file"
          accept=".mp4,.mov,.mkv,.webm"
          :disabled="busy"
          @change="chooseFile"
        >
        <select
          v-model="providerId"
          aria-label="视觉理解模型"
          :disabled="busy"
        >
          <option
            disabled
            value=""
          >
            选择视觉理解模型
          </option>
          <option
            v-for="provider in providers"
            :key="provider.id"
            :value="provider.id"
          >
            {{ provider.name }}
          </option>
        </select>
        <label><input
          v-model="transcribe"
          type="checkbox"
          :disabled="busy"
        >转录原视频台词</label>
        <button
          class="analysis-button"
          :disabled="busy || !file || !providerId"
          @click="create"
        >
          上传并分析
        </button>
        <select
          :value="job && job.id || ''"
          aria-label="历史分析任务"
          :disabled="busy"
          @change="loadJob($event.target.value)"
        >
          <option value="">
            历史分析任务
          </option>
          <option
            v-for="item in jobs"
            :key="item.id"
            :value="item.id"
          >
            {{ item.source_name }} · {{ statusLabel(item.status) }}
          </option>
        </select>
      </div>
      <p v-if="!providers.length">
        暂无可用视觉模型，请管理员配置支持多图输入的视觉理解模型。
      </p>
      <p
        v-if="error"
        role="alert"
        class="analysis-error"
      >
        {{ error }}
      </p>
      <p
        v-if="notice"
        role="status"
      >
        {{ notice }}
      </p>
      <template v-if="job">
        <div
          v-show="step === 'shots'"
          class="analysis-status"
        >
          <strong>{{ job.source_name }}</strong>
          <span>{{ statusLabel(job.status) }} · {{ phaseLabel(job.phase) }} · {{ completedCount }}/{{ job.shots.length }} 镜头</span>
          <button
            class="analysis-button"
            :disabled="busy || running"
            @click="reload"
          >
            读取最新版本并核对
          </button>
          <button
            v-if="['failed', 'partial', 'queued', 'running'].includes(job.status)"
            class="analysis-button"
            :disabled="busy"
            @click="retry()"
          >
            解读待处理镜头 / 重试任务
          </button>
          <button
            v-if="!running && document.shots.length"
            class="analysis-button"
            :disabled="busy || dirty"
            @click="editSegmentation"
          >
            校正镜头边界
          </button>
        </div>
        <div
          v-if="segmentRows"
          class="analysis-segmentation"
        >
          <p>调整结束时间会同步下一镜头的开始时间。边界改变的镜头将清空旧解读；保存后需点击“解读待处理镜头”，不会自动调用模型。</p>
          <div
            v-for="(segment, segmentIndex) in segmentRows"
            :key="segment.id"
            class="analysis-controls"
          >
            <span>镜头 {{ segmentIndex + 1 }} · 从 {{ Number(segment.start_seconds).toFixed(3) }} 秒至</span>
            <input
              :value="segment.end_seconds"
              type="number"
              step="0.01"
              aria-label="镜头结束时间"
              :disabled="!!pendingSegmentation || busy || isImported(segment.id) || segmentIndex === segmentRows.length - 1 || isImported(segmentRows[segmentIndex + 1].id)"
              @change="changeBoundary(segmentIndex, $event.target.value)"
            >
            <span>秒</span>
            <button
              class="analysis-button"
              :disabled="busy || !!pendingSegmentation || isImported(segment.id) || segment.end_seconds - segment.start_seconds < 0.2"
              @click="splitSegment(segmentIndex)"
            >
              从中间拆分
            </button>
            <button
              v-if="segmentIndex < segmentRows.length - 1"
              class="analysis-button"
              :disabled="busy || !!pendingSegmentation || isImported(segment.id) || isImported(segmentRows[segmentIndex + 1].id)"
              @click="mergeSegment(segmentIndex)"
            >
              与下一镜头合并
            </button>
          </div>
          <button
            class="analysis-button"
            :disabled="busy || !dirty"
            @click="saveSegmentation"
          >
            {{ pendingSegmentation ? '重试原边界保存' : '保存边界校正' }}
          </button>
          <button
            class="analysis-button"
            :disabled="busy || !!pendingSegmentation"
            @click="discardSegmentation"
          >
            归档并退出边界校正
          </button>
        </div>
        <p
          v-if="job.error"
          class="analysis-error"
        >
          {{ job.error }}
        </p>
        <p>运镜和动作是多帧推断，请结合原视频核对。台词按识别片段的起点归属镜头，跨镜头引用保留在分析记录中。</p>
        <p v-if="job.facts.transcription">
          台词转录：{{ transcriptionLabel(job.facts.transcription.status) }} {{ job.facts.transcription.error || '' }}
        </p>
        <p v-if="savedReceipt">
          {{ savedReceipt.message }} 关闭此流程后可在画布继续编辑。
        </p>
        <div
          v-if="remoteJob"
          class="analysis-conflict"
        >
          <p>已读取服务端最新状态，本地草稿仍保留。请核对下面的服务端候选与已导入镜头，再选择如何继续。</p>
          <candidate-comparison
            :local-rows="document.shots"
            :remote-rows="remoteJob.candidate.shots || []"
            :fields="comparisonFields"
          />
          <button
            class="analysis-button"
            :disabled="busy"
            @click="resolveConflict(true)"
          >
            核对完成：保留本地候选，使用最新基础版本
          </button>
          <button
            class="analysis-button"
            :disabled="busy"
            @click="resolveConflict(false)"
          >
            归档本地草稿，载入服务端候选
          </button>
        </div>
        <div
          v-for="(row, index) in document.shots"
          v-show="step === 'shots'"
          :key="row.id"
          class="analysis-shot"
        >
          <div class="shot-heading">
            <label><input
              v-model="row.selected"
              type="checkbox"
              :disabled="editorLocked || isImported(row.id)"
              @change="markDirty"
            >镜头 {{ index + 1 }}</label>
            <span>{{ rangeLabel(row.id) }}</span>
            <span v-if="isImported(row.id)">已导入</span>
            <button
              class="analysis-button"
              :disabled="busy || previewLoading === row.id"
              @click="playPreview(row.id)"
            >
              {{ previewLoading === row.id ? '载入中…' : '播放原镜头（静音）' }}
            </button>
            <button
              v-if="shotFacts(row.id).status === 'failed'"
              class="analysis-button"
              :disabled="busy || running"
              @click="retry(row.id)"
            >
              重试此镜头
            </button>
          </div>
          <div class="shot-frames">
            <img
              v-for="(url, frameIndex) in frames[row.id] || []"
              :key="frameIndex"
              :src="url"
              :alt="`镜头 ${index + 1} 采样画面 ${frameIndex + 1}`"
            >
          </div>
          <video
            v-if="previewShotId === row.id && previewUrl"
            :src="previewUrl"
            controls
            playsinline
            preload="metadata"
            class="shot-preview"
          />
          <p
            v-if="shotFacts(row.id).error"
            class="analysis-error"
          >
            {{ shotFacts(row.id).error }}
          </p>
          <p v-if="shotFacts(row.id).analysis && shotFacts(row.id).analysis.camera_movement">
            运镜参考：{{ shotFacts(row.id).analysis.camera_movement }}
          </p>
          <p v-if="shotFacts(row.id).analysis && shotFacts(row.id).analysis.action">
            动作参考：{{ shotFacts(row.id).analysis.action }}
          </p>
          <p
            v-for="(item, uncertaintyIndex) in (shotFacts(row.id).analysis || {}).uncertainties || []"
            :key="`u-${uncertaintyIndex}`"
          >
            待核对：{{ item }}
          </p>
          <label>画面描述<textarea
            v-model="row.scene_description"
            :disabled="editorLocked"
            @input="markDirty"
          /></label>
          <label>图片提示词<textarea
            v-model="row.image_prompt"
            :disabled="editorLocked"
            @input="markDirty"
          /></label>
          <label>旁白 / 台词<textarea
            v-model="row.narration_text"
            :disabled="editorLocked"
            @input="markDirty"
          /></label>
          <label>计划生成时长（秒）<input
            v-model.number="row.duration_seconds"
            type="number"
            min="0.1"
            max="86400"
            step="0.1"
            :disabled="editorLocked"
            @input="markDirty"
          ></label>
        </div>
        <footer v-if="document.shots.length && !running && step === 'shots'">
          <span>已选择 {{ selectedCount }} 个镜头，将追加到现有分镜；保留已有内容。</span>
          <button
            class="analysis-button"
            :disabled="busy || (!dirty && !pendingSave) || !!pendingImport || !!segmentRows"
            @click="save"
          >
            {{ pendingSave ? '重试原草稿保存' : '保存分析草稿' }}
          </button>
          <button
            class="analysis-button"
            :disabled="busy || (!selectedCount && !pendingImport) || !!pendingSave || !!segmentRows"
            @click="importShots"
          >
            {{ pendingImport ? '重试原导入请求' : '追加导入选中分镜' }}
          </button>
          <button
            class="analysis-button"
            :disabled="busy || dirty || !!segmentRows || !job.imported_shot_ids.length"
            @click="step = 'roles'"
          >
            继续：角色与资产
          </button>
        </footer>
        <video-remake-panel
          v-if="!running"
          v-show="step !== 'shots'"
          ref="remake"
          :key="job.id"
          :project-id="projectId"
          :job="job"
          :view="step"
          :parent-dirty="dirty || !!segmentRows || !!pendingImport || !!pendingSave"
          @changed="refreshCreativeState"
          @navigate="step = $event"
        />
      </template>
    </div>
  </section>
</template>

<script>
import videoAnalysis from '@/api/videoAnalysis';
import VideoRemakePanel from './VideoRemakePanel.vue';
import CandidateComparison from './CandidateComparison.vue';

const uuid = () => {
  if (window.crypto.randomUUID) return window.crypto.randomUUID();
  const bytes = window.crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
};

export default {
  name: 'VideoAnalysisPanel',
  components: { VideoRemakePanel, CandidateComparison },
  props: { projectId: { type: String, required: true } },
  data() {
    return { opened: true, step: 'shots', busy: false, error: '', notice: '', file: null, providerId: '', transcribe: false,
      providers: [], jobs: [], job: null, document: { shots: [] }, frames: {}, dirty: false,
      timer: null, generation: 0, uploadRequest: null, pendingImport: null, pendingSave: null, savedReceipt: null,
      remoteJob: null, previewUrl: '', previewShotId: '', previewLoading: '', segmentRows: null, pendingSegmentation: null };
  },
  computed: {
    steps() { return [{ id: 'shots', label: '1. 镜头与分镜' }, { id: 'roles', label: '2. 角色与资产' }, { id: 'generate', label: '3. 批量生成' }, { id: 'tasks', label: '4. 任务与剪辑' }]; },
    comparisonFields() { return [{ key: 'scene_description', label: '画面描述' }, { key: 'image_prompt', label: '图片提示词' }, { key: 'narration_text', label: '旁白' }, { key: 'duration_seconds', label: '计划时长' }]; },
    running() { return this.job && ['queued', 'running'].includes(this.job.status); },
    completedCount() { return this.job ? this.job.shots.filter((s) => s.status === 'completed').length : 0; },
    selectedCount() { return this.document.shots.filter((s) => s.selected && !this.isImported(s.id)).length; },
    storageKey() { return `video-analysis-draft:${this.projectId}`; },
    editorLocked() { return this.busy || this.running || !!this.pendingImport || !!this.pendingSave || !!this.segmentRows; },
  },
  mounted() { window.addEventListener('beforeunload', this.beforeUnload); this.initialize(); },
  beforeDestroy() {
    this.generation += 1;
    clearTimeout(this.timer);
    this.releaseFrames();
    if (this.previewUrl) URL.revokeObjectURL(this.previewUrl);
    window.removeEventListener('beforeunload', this.beforeUnload);
  },
  methods: {
    hasUnsavedChanges() { return Boolean(this.dirty || this.pendingImport || this.pendingSave || this.pendingSegmentation || this.$refs.remake?.hasUnsavedChanges()); },
    async refreshCreativeState() {
      if (this.dirty || this.pendingImport || this.pendingSave || this.segmentRows) {
        this.notice = '角色或复刻任务已更新；当前分镜草稿保留，请保存后重新读取。'; return;
      }
      try { this.job = await videoAnalysis.read(this.projectId, this.job.id); }
      catch (e) { this.showError(e); }
    },
    async initialize() {
      try {
        [this.providers, this.jobs] = await Promise.all([videoAnalysis.providers(this.projectId), videoAnalysis.list(this.projectId)]);
        const draft = this.readDraft();
        if (!this.job && (draft || this.jobs.length)) await this.loadJob(draft ? draft.jobId : this.jobs[0].id);
      } catch (e) { this.showError(e); }
    },
    statusLabel(status) { return ({ queued: '等待队列', running: '分析中', completed: '待核对', partial: '有镜头待补充解读', failed: '失败' })[status] || status; },
    phaseLabel(phase) { return ({ queued: '等待执行', inspection: '媒体核验', transcription: '台词转录', detection: '镜头检测', understanding: '逐镜解读', review: '候选预览' })[phase] || phase; },
    transcriptionLabel(status) { return ({ not_requested: '未启用，可手动填写', completed: '已完成，请核对', no_audio: '源视频没有音轨', unavailable: '未配置', failed: '失败' })[status] || status; },
    shotFacts(id) { return this.job.shots.find((s) => s.id === id) || {}; },
    isImported(id) { return Boolean(this.job && (this.job.imported_shot_ids || []).includes(id)); },
    rangeLabel(id) { const s = this.shotFacts(id); return `${Number(s.start_seconds).toFixed(2)}～${Number(s.end_seconds).toFixed(2)} 秒`; },
    beforeUnload(event) { if (this.dirty || this.pendingImport || this.pendingSave) { event.preventDefault(); event.returnValue = ''; } },
    markDirty() {
      this.dirty = true;
      // Keep an uncertain import unchanged for exact retries; edits become a new request only after resolution.
      this.persistDraft();
    },
    readDraft() {
      try { return JSON.parse(sessionStorage.getItem(this.storageKey) || 'null'); }
      catch (e) { this.notice = '浏览器恢复草稿不可读取，请先保存当前内容。'; return null; }
    },
    persistDraft() {
      if (!this.job) return;
      try {
        sessionStorage.setItem(this.storageKey, JSON.stringify({ jobId: this.job.id, revision: this.job.revision,
          storyboardRevision: this.job.storyboard_revision, document: this.document,
          pendingImport: this.pendingImport, pendingSave: this.pendingSave,
          segmentRows: this.segmentRows, pendingSegmentation: this.pendingSegmentation }));
      } catch (e) { this.notice = '浏览器无法保存恢复草稿，请先保存分析草稿再离开。'; }
    },
    chooseFile(event) { this.file = event.target.files[0] || null; this.uploadRequest = null; },
    async playPreview(shotId) {
      const generation = this.generation;
      this.previewLoading = shotId;
      try {
        const blob = await videoAnalysis.preview(this.projectId, this.job.id, shotId);
        if (generation !== this.generation) return;
        if (this.previewUrl) URL.revokeObjectURL(this.previewUrl);
        this.previewUrl = URL.createObjectURL(blob); this.previewShotId = shotId;
      } catch (e) { this.showError(e); } finally { this.previewLoading = ''; }
    },
    showError(e) {
      const data = e.response && e.response.data;
      this.error = typeof data === 'string' ? data : data ? JSON.stringify(data) : '请求失败，请保留草稿后重试。';
    },
    async create() {
      if (this.hasUnsavedChanges()) { this.error = '请先保存当前分镜和角色草稿，或核对未确认的提交结果。'; return; }
      if (this.file.size > 500 * 1024 * 1024) { this.error = '文件不能超过 500 MB。'; return; }
      this.busy = true; this.error = '';
      if (!this.uploadRequest) this.uploadRequest = { id: uuid(), providerId: this.providerId, transcribe: this.transcribe };
      try {
        const job = await videoAnalysis.create(this.projectId, this.file, this.uploadRequest.providerId, this.uploadRequest.id, this.uploadRequest.transcribe);
        this.uploadRequest = null;
        this.jobs = await videoAnalysis.list(this.projectId);
        await this.loadJob(job.id);
      } catch (e) { this.showError(e); } finally { this.busy = false; }
    },
    async loadJob(id) {
      if (!id) return;
      if (this.hasUnsavedChanges()) { this.error = '当前有分镜或角色草稿，请先保存或核对。'; return; }
      clearTimeout(this.timer);
      const generation = ++this.generation;
      try {
        const job = await videoAnalysis.read(this.projectId, id);
        if (generation !== this.generation) return;
        if (this.job && this.job.id !== job.id) this.savedReceipt = null;
        this.job = job;
        this.segmentRows = null;
        this.document = JSON.parse(JSON.stringify(job.candidate.shots ? job.candidate : { shots: [] }));
        for (const row of this.document.shots) if (this.isImported(row.id)) row.selected = false;
        const draft = this.readDraft();
        if (draft && draft.jobId === id) {
          this.document = draft.document; this.pendingImport = draft.pendingImport; this.pendingSave = draft.pendingSave || null;
          this.segmentRows = draft.segmentRows || null; this.pendingSegmentation = draft.pendingSegmentation || null;
          this.dirty = true;
          this.notice = draft.revision === job.revision ? '已恢复本地草稿。' : '已恢复旧版本本地草稿，请与服务端核对后再提交；不会自动覆盖。';
          this.job.revision = draft.revision;
          this.job.storyboard_revision = draft.storyboardRevision;
        }
        await this.loadFrames(generation);
        if (this.running) this.schedulePoll(generation);
      } catch (e) { this.showError(e); }
    },
    schedulePoll(generation) {
      this.timer = setTimeout(async () => {
        try {
          const current = await videoAnalysis.read(this.projectId, this.job.id);
          if (generation !== this.generation) return;
          if (!this.dirty && !this.pendingImport && !this.pendingSave) {
            this.job = current;
            this.document = JSON.parse(JSON.stringify(current.candidate.shots ? current.candidate : { shots: [] }));
          }
          if (['queued', 'running'].includes(current.status)) this.schedulePoll(generation);
          else await this.loadFrames(generation);
        } catch (e) { this.showError(e); }
      }, 2500);
    },
    releaseFrames() { Object.values(this.frames).flat().forEach((url) => URL.revokeObjectURL(url)); this.frames = {}; },
    async loadFrames(generation) {
      this.releaseFrames();
      const shots = this.job.shots;
      // Bound concurrent downloads and keep all media behind authenticated API requests.
      for (const shot of shots) {
        if (generation !== this.generation) return;
        const urls = await Promise.all(shot.frames.map(async (frame) => {
          try { return URL.createObjectURL(await videoAnalysis.frame(this.projectId, this.job.id, shot.id, frame.index)); }
          catch (e) { this.notice = '部分关键帧载入失败，可重新读取；本地草稿不会被覆盖。'; return null; }
        }));
        if (generation !== this.generation) { urls.filter(Boolean).forEach((url) => URL.revokeObjectURL(url)); return; }
        this.$set(this.frames, shot.id, urls.filter(Boolean));
      }
    },
    async reload() {
      if (this.pendingImport || this.pendingSave || this.pendingSegmentation) { this.error = '提交结果尚不确定，请先重试原请求。'; return; }
      if (!this.dirty) { await this.loadJob(this.job.id); return; }
      try { this.remoteJob = await videoAnalysis.read(this.projectId, this.job.id); }
      catch (e) { this.showError(e); }
    },
    resolveConflict(keepLocal) {
      const remote = this.remoteJob;
      const localIds = this.document.shots.map((s) => s.id).sort().join(',');
      const remoteIds = (remote.candidate.shots || []).map((s) => s.id).sort().join(',');
      if (keepLocal && localIds !== remoteIds) { this.error = '镜头集合已变化，请归档本地草稿后载入服务端版本。'; return; }
      try { sessionStorage.setItem(`${this.storageKey}:archive:${Date.now()}`, sessionStorage.getItem(this.storageKey) || JSON.stringify(this.document)); }
      catch (e) { this.error = '无法归档草稿，请先复制本地内容后再操作。'; return; }
      this.job = remote;
      if (!keepLocal) { this.document = JSON.parse(JSON.stringify(remote.candidate)); this.segmentRows = null; }
      for (const row of this.document.shots) if (this.isImported(row.id)) row.selected = false;
      this.remoteJob = null; this.error = ''; this.dirty = keepLocal;
      if (keepLocal) this.persistDraft(); else sessionStorage.removeItem(this.storageKey);
      this.notice = '已保留归档并载入核对后的版本。';
    },
    async save() {
      if (this.pendingImport) { this.error = '请先重试原导入请求，确认是否已保存。'; return; }
      this.busy = true; this.error = '';
      if (!this.pendingSave) {
        this.pendingSave = JSON.parse(JSON.stringify({ schema_version: 1, request_id: uuid(),
          base_revision: this.job.revision, document: this.document }));
        this.persistDraft();
      }
      try {
        const result = await videoAnalysis.save(this.projectId, this.job.id, this.pendingSave);
        this.job = { ...result, storyboard_revision: this.job.storyboard_revision };
        this.pendingSave = null;
        this.dirty = false; sessionStorage.removeItem(this.storageKey); this.notice = '分析草稿已保存，尚未导入正式分镜。';
      } catch (e) {
        if (e.response && [400, 404, 409].includes(e.response.status)) { this.pendingSave = null; this.persistDraft(); }
        this.showError(e);
      } finally { this.busy = false; }
    },
    async retry(shotId) {
      if (this.dirty || this.pendingImport || this.pendingSave || this.segmentRows) { this.error = '重试前请先保存草稿、退出边界校正或确认提交结果。'; return; }
      this.busy = true; this.error = '';
      try {
        await videoAnalysis.retry(this.projectId, this.job.id, { base_revision: this.job.revision, shot_id: shotId });
        await this.loadJob(this.job.id);
      } catch (e) { this.showError(e); } finally { this.busy = false; }
    },
    editSegmentation() {
      if (this.pendingImport || this.pendingSave) { this.error = '请先核对未确认的提交结果。'; return; }
      this.segmentRows = this.job.shots.map(({ id, start_seconds, end_seconds }) => ({ id, start_seconds, end_seconds }));
    },
    changeBoundary(index, value) {
      const seconds = Number(value);
      this.segmentRows[index].end_seconds = seconds;
      this.segmentRows[index + 1].start_seconds = seconds;
      this.markDirty();
    },
    splitSegment(index) {
      const row = this.segmentRows[index];
      const middle = (row.start_seconds + row.end_seconds) / 2;
      this.segmentRows.splice(index, 1, { ...row, end_seconds: middle },
        { id: uuid(), start_seconds: middle, end_seconds: row.end_seconds });
      this.markDirty();
    },
    mergeSegment(index) {
      this.segmentRows.splice(index, 2, { ...this.segmentRows[index], end_seconds: this.segmentRows[index + 1].end_seconds });
      this.markDirty();
    },
    discardSegmentation() {
      try { sessionStorage.setItem(`${this.storageKey}:archive:${Date.now()}`, JSON.stringify({ segmentRows: this.segmentRows, document: this.document })); }
      catch (e) { this.error = '归档失败，请先复制内容后再退出。'; return; }
      this.segmentRows = null; this.dirty = false; sessionStorage.removeItem(this.storageKey);
    },
    async saveSegmentation() {
      this.busy = true; this.error = '';
      if (!this.pendingSegmentation) {
        this.pendingSegmentation = JSON.parse(JSON.stringify({ schema_version: 1, request_id: uuid(),
          base_revision: this.job.revision, document: { shots: this.segmentRows } }));
        this.persistDraft();
      }
      try {
        await videoAnalysis.segmentation(this.projectId, this.job.id, this.pendingSegmentation);
        this.pendingSegmentation = null; this.segmentRows = null; this.dirty = false;
        sessionStorage.removeItem(this.storageKey);
        await this.loadJob(this.job.id);
        this.notice = '边界已保存，点击“解读待处理镜头”重新分析改变的镜头。';
      } catch (e) {
        if (e.response && [400, 404, 409].includes(e.response.status)) { this.pendingSegmentation = null; this.persistDraft(); }
        this.showError(e);
      } finally { this.busy = false; }
    },
    async importShots() {
      this.busy = true; this.error = '';
      if (!this.pendingImport) {
        this.pendingImport = JSON.parse(JSON.stringify({ schema_version: 1, request_id: uuid(),
          analysis_revision: this.job.revision, base_revision: this.job.storyboard_revision, document: this.document }));
        this.persistDraft();
      }
      try {
        this.savedReceipt = await videoAnalysis.import(this.projectId, this.job.id, this.pendingImport);
        this.pendingImport = null; this.dirty = false;
        sessionStorage.removeItem(this.storageKey);
        this.notice = this.savedReceipt.message;
        this.$emit('imported', this.savedReceipt);
        await this.loadJob(this.job.id);
      } catch (e) {
        // A definite rejection permits a new request after the user resolves the conflict.
        if (e.response && [400, 404, 409].includes(e.response.status)) { this.pendingImport = null; this.persistDraft(); }
        this.showError(e);
      } finally { this.busy = false; }
    },
  },
};
</script>

<style scoped>
.video-analysis { padding: 10px 20px; color: var(--text-primary, #253047); }
.analysis-button { padding: 9px 17px; border: 1px solid #ced7e2; border-radius: 999px; background: #fff; color: #253047; cursor: pointer; transition: all .2s ease; }
.analysis-button:hover:not(:disabled) { border-color: #22b8cf; box-shadow: 0 4px 14px #22b8cf24; transform: translateY(-2px); }
.analysis-button:disabled { opacity: .5; cursor: default; }
.analysis-panel { margin-top: 12px; padding: 20px; border: 1px solid #dce4ed; border-top: 3px solid #39bccc; border-radius: 18px; background: #ffffffed; max-height: 75vh; overflow-y: auto; }
header h2 { font-size: 18px; margin: 0; }
p { font-size: 13px; line-height: 1.6; }
.analysis-controls, .analysis-status, .shot-heading, footer { display: flex; flex-wrap: wrap; align-items: center; gap: 12px; margin: 14px 0; }
input, select, textarea { color: inherit; background: transparent; border: 1px solid #cdd6e2; border-radius: 8px; padding: 8px; max-width: 100%; }
.analysis-shot { padding: 16px 0; border-top: 1px solid #dce4ed; }
.analysis-shot label { display: block; font-size: 13px; margin: 10px 0; }
textarea { display: block; box-sizing: border-box; width: 100%; min-height: 70px; margin-top: 6px; resize: vertical; }
.shot-frames { display: flex; gap: 8px; overflow-x: auto; }
.shot-frames img { max-width: 30%; height: 140px; object-fit: contain; border-radius: 8px; background: #121c2d; }
.analysis-error { color: #bd3446; }
.shot-preview { display: block; width: min(100%, 640px); max-height: 360px; margin: 12px 0; }
.analysis-conflict pre { white-space: pre-wrap; max-height: 240px; overflow: auto; font-size: 12px; }
.layout-shell.theme-dark .video-analysis { color: #e2e8f0; }
.layout-shell.theme-dark .analysis-panel { background: #182233f5; border-color: #34445b; border-top-color: #39bccc; }
.layout-shell.theme-dark .analysis-button { background: #202d40; color: #e2e8f0; border-color: #45556b; }
.layout-shell.theme-dark select option { background: #202d40; }
</style>
