import apiClient from '@/services/apiClient';

const base = (projectId) => `/projects/projects/${projectId}/video-analyses/`;
export default {
  list: (projectId) => apiClient.get(base(projectId)),
  providers: (projectId) => apiClient.get(`${base(projectId)}providers/`),
  create(projectId, file, providerId, requestId, transcribe = false, normalizeCharacters = true) {
    const data = new FormData();
    data.append('file', file);
    data.append('provider_id', providerId);
    data.append('request_id', requestId);
    data.append('transcribe', String(transcribe));
    data.append('normalize_characters', String(normalizeCharacters));
    return apiClient.post(base(projectId), data, { headers: { 'Content-Type': 'multipart/form-data' } });
  },
  read: (projectId, jobId) => apiClient.get(`${base(projectId)}${jobId}/`),
  save: (projectId, jobId, data) => apiClient.put(`${base(projectId)}${jobId}/candidate/`, data),
  segmentation: (projectId, jobId, data) => apiClient.put(`${base(projectId)}${jobId}/segmentation/`, data),
  characters: (projectId, jobId, data) => apiClient.put(`${base(projectId)}${jobId}/characters/`, data),
  remakeProviders: (projectId) => apiClient.get(`${base(projectId)}remake-providers/`),
  characterAssets: (projectId) => apiClient.get(`${base(projectId)}character-assets/`),
  editors: (projectId) => apiClient.get(`${base(projectId)}editors/`),
  timeline: (projectId, jobId, runId, data) => apiClient.post(`${base(projectId)}${jobId}/runs/${runId}/timeline/`, data),
  runs: (projectId, jobId) => apiClient.get(`${base(projectId)}${jobId}/runs/`),
  submitRun: (projectId, jobId, data) => apiClient.post(`${base(projectId)}${jobId}/runs/`, data),
  controlRun: (projectId, jobId, runId, action) => apiClient.post(`${base(projectId)}${jobId}/runs/${runId}/control/`, { action }),
  runMedia: (projectId, jobId, runId, file, download = false) => apiClient.get(
    `${base(projectId)}${jobId}/runs/${runId}/media/${file}/`, { responseType: 'blob', params: { download: download ? '1' : '0' } }
  ),
  retry: (projectId, jobId, data) => apiClient.post(`${base(projectId)}${jobId}/retry/`, data),
  import: (projectId, jobId, data) => apiClient.post(`${base(projectId)}${jobId}/import/`, data),
  frame: (projectId, jobId, shotId, index) => apiClient.get(
    `${base(projectId)}${jobId}/frames/${shotId}/${index}/`, { responseType: 'blob' }
  ),
  preview: (projectId, jobId, shotId) => apiClient.get(
    `${base(projectId)}${jobId}/preview/${shotId}/`, { responseType: 'blob' }
  ),
};
