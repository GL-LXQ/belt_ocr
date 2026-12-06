export interface Envelope<T> {
  success: boolean
  data: T
  message: string
}
export interface MachineRegion {
  roi_x: number
  roi_y: number
  roi_width: number
  roi_height: number
}
export interface MachineDefaults extends MachineRegion {
  motion_roi_top: number
  motion_roi_bottom: number
  cold_start_duration_ms: number
  cold_start_interval_ms: number
  frequency_roi_x: number
  frequency_roi_y: number
  frequency_roi_width: number
  frequency_roi_height: number
  frequency_exposure: number
}
export interface Machine extends MachineDefaults {
  id: number
  machine_name: string
  camera_serial: string
  frequency_meter_serial: string
  di_channel: number | null
  enabled: boolean
  remark: string
  capture_fps: number | null
  created_at?: string
  updated_at?: string
}
export interface RuntimeMachine {
  updated_at?: string | null
  id: string
  machine_name: string
  camera_serial: string
  frequency_meter_serial: string
  enabled: boolean
  camera_state: string
  camera_error: string
  failure_reason: string
  status: 'online' | 'offline' | 'fault'
  warning: string
  warning_version: number
  active_cycle_id: string | null
  waiting_cycle_reset: boolean
  inflight_count: number
}
export interface RuntimeCycle {
  machine_id: string
  cycle_id: string
  state: string
  onsite_phase_closed: boolean
  stages: Record<string, string>
  recognized_lines: string[]
  final_frequency_hz: number | null
  start_time: string | null
  finish_time: string | null
  errors: string[]
}
export interface ModelReviewJob {
  job_id: string | null
  status: 'idle' | 'running' | 'stopping' | 'cleanup_failed'
  source: 'manual' | 'automatic' | null
  total: number
  processed: number
  succeeded: number
  failed: number
  skipped: number
  error: string
}
export interface ModelReviewSettings {
  auto_enabled: boolean
  start_time: string
  end_time: string
}
export interface Snapshot {
  abnormal_events_revision?: number
  abnormal_events_latest_id?: number
  model_review?: ModelReviewJob
  model_review_settings?: ModelReviewSettings
  model_review_revision?: number
  io_status?: 'connected' | 'disconnected' | null
  status: 'stopped' | 'starting' | 'running' | 'stopping' | 'failed'
  running: boolean
  failure: string
  failure_summary: string
  cleanup_failed: boolean
  started_at: string | null
  sequence: number
  machines: RuntimeMachine[]
  cycles: RuntimeCycle[]
}
export interface ReviewItem {
  category: 'long' | '>8' | '8' | '3' | '2'
  text: string
}
export interface ModelReviewSuggestion {
  revision: string
  items: ReviewItem[]
  retained_filenames: string[]
  model_id: string
}
export interface ModelReviewEntry {
  cycle_id: string
  revision: string
}
export interface ModelReviewPreview {
  entries: ModelReviewEntry[]
  skipped: { cycle_id: string; reason: string }[]
  retained_count: number
  delete_count: number
  missing_eight_count: number
  missing_frequency_count: number
}
export interface ModelReviewConfirmation extends Partial<ReviewResult> {
  cycle_id: string
  status: 'succeeded' | 'skipped' | 'failed'
  reason?: string
}
export interface ModelReviewConfirmResult {
  entries: ModelReviewConfirmation[]
}
export interface FrequencyRange {
  minimum_frequency_hz: string
  maximum_frequency_hz: string
}
export interface CycleRecord {
  cycle_id: string
  machine_id: string
  machine_name: string
  start_time?: string
  finish_time: string
  recognized_lines: string[]
  backup_lines?: string[]
  matched_backup_lines?: string[]
  recognized_items?: { category: ReviewItem['category'] | null; text: string }[]
  final_frequency_hz: number | null
  original_frequency_hz?: number | null
  reviewed_frequency_hz?: number | null
  frequency_reviewed?: boolean
  evidence_directory: string
  needs_review: boolean
  review_reason?: string | null
  reviewed_at: string | null
  reviewed_lines: string[] | null
  reviewed_items?: ReviewItem[] | null
  model_review_suggestion?: ModelReviewSuggestion | null
  model_review_error?: string | null
  retained_evidence_filenames?: string[] | null
  evidence_cleanup_pending?: boolean
  evidence_cleanup_failed_count?: number
}
export interface RecordPage {
  records: CycleRecord[]
  page: number
  page_size: number
  total: number
  total_capped?: boolean
  total_pages: number
  unavailable_months: string[]
}
export interface RecordMachine {
  machine_id: string
  machine_name: string
}
export type AdditionalTextLength = 'long' | '8' | '3' | '2'
export const textLengthOptions: { value: AdditionalTextLength; label: string }[] = [
  { value: 'long', label: '>8 位' },
  { value: '8', label: '8 位' },
  { value: '3', label: '3 位' },
  { value: '2', label: '2 位' },
]
export interface AdditionalTextCondition {
  length: AdditionalTextLength
  text: string
}
export interface RecordFilters {
  review_status: string
  machine_id: string
  start_date: string
  end_date: string
  text_query: string
  include_backup_text: boolean
  text_length: string
  additional_text_conditions: AdditionalTextCondition[]
}
export enum AbnormalHandlingStatus {
  PENDING = 'pending',
  HANDLED = 'handled',
}
export enum RuntimeEventType {
  MACHINE_STARTED = 'MachineStarted',
  MACHINE_CLOSED = 'MachineClosed',
  SHUTDOWN = 'Shutdown',
  IO_INTERRUPTED = 'IOInterrupted',
  IO_BASELINE_RECEIVED = 'IOBaselineReceived',
  CAPTURE_COMPLETED = 'CaptureCompleted',
  CAPTURE_FAILED = 'CaptureFailed',
  CAPTURE_SETTINGS_FAILED = 'CaptureSettingsFailed',
  OCR_COMPLETED = 'OCRCompleted',
  OCR_FAILED = 'OCRFailed',
  OCR_TIMEOUT = 'OCRTimeout',
  FREQUENCY_MEASURED = 'FrequencyMeasured',
  CYCLE_TIMEOUT = 'CycleTimeout',
}
export interface AbnormalEvent {
  occurrence_count?: number
  last_occurred_time?: string | null
  abnormal_event_id: number
  create_time: number
  update_time: number
  machine_id: string | null
  cycle_id: string | null
  event_type: RuntimeEventType | null
  event_id: string | null
  reason: string
  detail: string | null
  frequency_meter_serial: string | null
  frequency_value_hz: number | null
  capacity: number | null
  occupied: number | null
  handling_status: AbnormalHandlingStatus
  traceback_text?: string | null
}
export interface EvidenceImage {
  image_id: string
  filename: string
  url: string
  thumbnail_url: string
}
export interface EvidencePage {
  relative_directory?: string | null
  recommended_image_ids?: string[]
  suggestion_revision?: string | null
  images: EvidenceImage[]
  frequency_image: EvidenceImage | null
  state: string
  count: number | null
  page: number
  page_size: number
  total_pages: number
}
export interface ReviewResult {
  retained_count: number
  deleted_count: number
  cleanup_failed_count: number
  cleanup_pending: boolean
}
export type Configuration = Record<
  string,
  string | number | boolean | null | (number | string | boolean | null)[]
>
export interface BackendStatus {
  processRunning?: boolean
  retryAllowed?: boolean
  phase: 'starting' | 'ready' | 'stopping' | 'stopped' | 'failed'
  message: string
}
export interface GpuMemoryUsage {
  available: boolean
  used_gb: number | null
  total_gb: number | null
  peak_gb: number | null
}
export interface DiskStatus {
  available: boolean
  volume: string | null
  total_bytes: number | null
  used_bytes: number | null
  free_bytes: number | null
  status: 'normal' | 'warning' | 'critical' | 'unavailable'
}
