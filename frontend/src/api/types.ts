// D-599: one daemon waveform event since the last beat (position/track_change/pause/play/shuffle/loop)
export interface WaveformEvent {
  type: string;
  position_ms?: number | null;
  observed_ts?: number | null;
  title?: string | null;
  artist?: string | null;
  playing?: boolean;
  enabled?: boolean | null;
  mode?: string | null;
  received_at?: string | null;
}

export interface PublicStatus {
  event: { id: number; name: string; status: string; timezone: string } | null;
  day_index: number; // D-462: event day index (0 without an active event), drives the logo motif rotation
  server_version?: string;
  current: {
    title: string;
    artist: string;
    spotify_track_id: string | null;
    song_id: number | null; // MOD-385: internal Song id for the queue highlight
    position: number;
    duration_ms: number;
    added_by: string | null;
    added_by_role?: string | null; // D-466: role badge logic on the current-song line
    added_by_role_display_name?: string | null;
    privileged?: boolean;
    progress_ms: number;
    position_ms: number | null;
    is_playing: boolean;
    paused: boolean;
    observed_at: string | null;
    source: "daemon" | "web_api";
    track_id: string | null;
    cover_url: string | null;
    cover_url_300: string | null; // block 6: ~300px variant for the large cover
    cover_url_large?: string | null; // D-513: large source (smallest > 300 px, usually 640x640)
    queue_state: "ok" | "foreign_playlist" | "manual_queue" | "unknown";
    waveform_recording_status?: "growing" | "complete" | "partial" | "invalidated" | null; // D-472/D-487: daemon mode, live recording state of the current song
    waveform_blocks_collected?: number; // D-484: daemon mode, confirmed 100 ms blocks so far
    waveform_live?: Record<string, [number, number]>; // D-484: daemon mode, 100 ms slot -> [l, r] RMS values (0..1)
    waveform_bpm?: number | null; // D-499: daemon mode, live BPM of the current song (recorded parts so far)
    waveform_energy?: number | null; // D-549: daemon mode, live energy score of the current song (0..100, null without data)
    waveform_key?: { key: number; mode: number } | null; // D-515: daemon mode, tonality of the current song
    waveform_record_mode?: "initial" | "full_revalidation" | "partial_refetch" | null; // D-544: daemon mode, recording mode of the current song (null outside daemon mode / without recording need)
    waveform_flags?: Record<string, string[]> | null; // D-572: daemon mode, live per-block feature flags of the current song (null = no flag data)
    waveform_events?: WaveformEvent[]; // D-599: daemon mode, latest waveform events (position/state changes) from the snapshot
    latency_ms?: number | null; // D-521: measured transport delay of the last heartbeat beat
  } | null;
  queue: {
    position: number | null; // B4: null for removed songs (listed at the end)
    removed?: boolean; // B4: played song removed from the Spotify playlist (ENTFERNT)
    removed_at?: string | null; // B4
    title: string;
    artist: string;
    duration_ms: number;
    spotify_track_id: string;
    song_id: number; // MOD-385
    added_by: string | null;
    added_by_role: string | null;
    added_by_role_display_name: string | null; // B3: Role.display_name for the badge
    privileged: boolean;
    added_at: string; // B1: ISO timestamp of the add, shown in queue line 3
    cover_url: string | null;
    cover_url_300?: string | null; // D-458: 300px variant for the detail dialog cover
    cover_url_large?: string | null; // D-513: large source for the large covers
  }[];
  total_duration_ms: number;
  next_reset_ts: string | null;
  playlist_url: string | null;
  default_role: string;
  current_track_id: string | null;
  volume_percent: number | null;
  volume_mode: "everyone" | "admin" | "schedule" | null; // null without an active event; slider mode on this page
  volume_schedule_percent: number | null; // interpolated schedule value at the current event minute (mode "schedule"), else null
  active_device_name: string | null;
  foreign_context: boolean;
  sunrise_source: string;
  reset_mode_label: string; // block 10/12: label of the configured reset mode
  waveform_source?: "off" | "api" | "daemon"; // D-470/D-490: configured waveform source (backend default "daemon")
  waveform_capture_available?: boolean | null; // D-472: daemon mode - false when the daemon is offline or has no loopback access
  waveform_recording_needed?: boolean | null; // D-492: daemon mode - true while the current song needs (re-)recording; drives the adaptive 1 s/5 s poll
}

export interface PublicStats {
  event: { id: number; name: string; status: string; timezone: string } | null;
  total_songs: number;
  total_duration_ms: number;
  top_songs: { title: string; count: number }[];
}

export interface MeOverview {
  event: { id: number; name: string; timezone: string } | null;
  day_index: number;
  budget_remaining_sec: number;
  gaming_done: boolean;
  bonus_claimed: boolean;
  next_reset_ts: string | null;
  songs: { id: number; title: string; artist: string; duration_ms: number; position: number | null; removed?: boolean; removed_at?: string | null; removable: boolean; cover_url: string | null; cover_url_300?: string | null; cover_url_large?: string | null; added_at: string | null; spotify_track_id: string; added_by?: string | null; added_by_role?: string | null; added_by_role_display_name?: string | null; default_role?: string | null }[]; // E6: added_at for the queue-style cards; D-453: waveform key; D-458: detail-dialog fields; R5/B4: removed songs listed at the end with position null
}

export interface Me {
  id: number;
  username: string;
  display_name?: string;
  role: string;
  role_display_name?: string;
  theme?: string; // D-452 + D-622: theme plugin id (theme-light|theme-dark|theme-black), default theme-dark
  features_visible?: boolean; // D-603: feature-group icons on queue/my-songs cards, default true
  permissions: Record<string, boolean>; // T2: effective permission matrix from the backend
}

export interface SearchResult {
  items: { id: string; title: string; artist: string; duration_ms: number; cover_url: string | null; in_playlist: boolean }[]; // MOD-397: in_playlist from the backend
  total: number;
  offset: number;
  limit: number;
}

export interface AdminSong {
  id: number;
  title: string;
  artist: string;
  duration_ms: number;
  cover_url: string | null; // MOD-387
  cover_url_300: string | null; // B4: ~300px variant, preferred for the large covers
  cover_url_large?: string | null; // D-513: large source, preferred for the large covers
  position: number;
  added_at: string;
  added_by: string | null;
  added_by_role: string | null;
  added_by_role_display_name: string | null; // B3: Role.display_name for the badge
  default_role: string;
  privileged: boolean;
  spotify_track_id: string; // D-458: Spotify link in the detail dialog
  waveform_complete?: boolean | null; // D-536: daemon mode only - coverage == 1.0; null in api/off mode
  removed?: boolean; // B4: played song removed from the Spotify playlist (ENTFERNT section)
  removed_at?: string | null; // B4
  added_by_user_id?: number | null; // B4: preselects the old user in the re-add dialog
}

export interface PlaylistView {
  playlist_id: string | null;
  playlist: { name: string | null; public: boolean | null; total_tracks: number | null };
  songs: AdminSong[];
  auto_shuffle: boolean; // MOD-399 (D-089)
  waveform_source?: "off" | "api" | "daemon"; // D-487: re-record button only in daemon mode
}

export interface AdminUser {
  id: number;
  username: string;
  display_name: string | null;
  role: string;
  login_disabled: boolean;
  is_admin_role: boolean;
  created_at: string;
  gaming_sessions: number;
}

export interface AuditEntry {
  id: number;
  ts: string;
  actor: string;
  action: string;
  payload: Record<string, unknown>;
  comment: string | null;
  spotify_snapshot_id: string | null;
  reverted: boolean;
  revert_of_id: number | null;
  revertible: boolean;
  is_override: boolean; // T4: server-side override definition
}

export interface MonitoringStatus {
  watchdog: { ts?: string; warnings: { code: string; message: string }[]; playing?: boolean; current_track?: string | null; volume_percent?: number | null; progress_ms?: number; shuffle_state?: boolean | null; repeat_state?: string | null };
  // D-102: client shuffle/loop from both sources (daemon preferred when fresh)
  shuffle_loop?: {
    web_api: { shuffle: boolean | null; loop: "off" | "track" | "playlist" | null };
    daemon: { shuffle: boolean | null; loop: "off" | "track" | "playlist" | null };
  };
  current_track: { title: string | null; artist: string | null; id: string | null; source?: string | null; observed_at?: string | null; position_ms?: number | null; duration_ms?: number | null; is_playing?: boolean; in_queue?: boolean; queue_state?: "ok" | "foreign_playlist" | "manual_queue" | "unknown"; added_by?: string | null; cover_url?: string | null; cover_url_300?: string | null; cover_url_large?: string | null; song_id?: number | null; position?: number; privileged?: boolean; added_by_role?: string | null; added_by_role_display_name?: string | null; default_role?: string | null }; // D-458: detail-dialog fields
  devices: {
    id: number;
    name: string;
    last_seen: string | null;
    spotify_process_status: string | null;
    listener_address: string | null;
    audio_devices: { id: string; name: string; is_default: boolean }[];
    default_device: string | null;
  }[];
  spotify_accounts: Record<string, { authorized_at: string; expires_at: string | null; has_tokens: boolean; scopes: string }>;
  auto_disable_shuffle?: boolean; // D-103
  volume_channel?: string; // global volume channel (webapi|daemon_os|daemon_spotify) persisted in app_settings
  next_reset_ts?: string | null; // D-443: same reset line as the public page
  sunrise_source?: string | null; // D-443: reset mode for the shared label
  server_time: string;
}

export interface LiveStats {
  event_id: number;
  api_calls_hour: { current: number; previous: number; current_by_family: Record<string, number>; previous_by_family?: Record<string, number> }; // D-460
  total_songs: number;
  total_duration_ms: number;
  per_user: { username: string; songs: number; total_ms: number }[];
  top_songs: { title: string; count: number }[];
  adds_per_day: Record<string, number>;
  budgets: { user_id: number; username: string; day_index: number; budget_remaining_sec: number; bonus_sec: number; gaming_done: boolean; bonus_claimed: boolean }[];
}

export interface ApiCallsDay {
  day: string;
  days: string[];
  minutes: { minute: string; counts: Record<string, number> }[];
}

export interface LogEntry {
  ts: string;
  level: string;
  logger: string;
  message: string;
  seq?: number;
  boot_id?: string;
  device_id?: number;
}

// PLG-ANF-011 (MOD-F1/F2/F4): plugin-contributed UI descriptors
export interface FeatureCatalogEntry {
  flag: string;
  color?: string;
  icon?: string; // sanitized SVG string (server-side)
  priority?: number;
  plugin?: string;
}

export interface FeaturesResponse {
  features: FeatureCatalogEntry[];
  // D-622: theme plugins; css = relative path of overrides.css inside the package,
  // served via /plugins-static/{plugin}/...
  themes: { plugin: string; name: string | null; tokens?: Record<string, string>; css?: string }[];
}

export interface PluginTabDescriptor {
  key: string;
  label: string;
  permission?: string;
  bundle?: string; // JS bundle path inside the plugin package
  url?: string; // static URL the bundle is served from
}

export interface PluginUiResponse {
  tabs: PluginTabDescriptor[];
  features: FeatureCatalogEntry[];
  themes: { plugin: string; name: string | null }[];
  bundles: { plugin: string; bundle: string; url?: string }[];
}
