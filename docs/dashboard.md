# Dashboard API

`GET /v1/dashboard` uses the same per-VM bearer token as the session API. It reads the existing session registry and cached resource sample; it does not contact the external history API, control agents, or collect separate history. Poll every five seconds over the deployment's authenticated HTTPS endpoint.

```json
{
  "version": 1,
  "sampledAt": 1780000000000,
  "runtime": { "ready": true, "configured": true, "version": "0.1.0" },
  "appConnectivity": "unknown",
  "resources": { "cpu": 12.5, "memory": 30, "disk": 20 },
  "resourceBytes": { "memoryUsedBytes": 4800000000, "memoryTotalBytes": 16000000000, "diskAvailableBytes": 80000000000, "diskTotalBytes": 100000000000 },
  "diskThresholds": { "warningBytes": 5000000000, "pauseBytes": 2000000000 },
  "agents": { "working": 0, "queued": 0, "waiting": 1, "failed": 0 },
  "storage": {
    "enabled": true, "level": "normal", "reason": "disk_capacity",
    "workspace_available_bytes": 80000000000, "history_available_bytes": 80000000000,
    "workspace_total_bytes": 100000000000, "history_total_bytes": 100000000000,
    "sampled_at": 1780000000000
  },
  "onboarding": { "localConnected": null, "offlineTaskVerified": null },
  "capabilities": { "settings": false, "updates": false },
  "sessionCount": 1,
  "sessions": [{
    "id": "cr_example", "title": "Codex session", "repository": "example",
    "harness": "codex", "model": null, "state": "waiting",
    "activity": "waiting", "lastActivity": 1780000000000
  }]
}
```

- Timestamps are Unix milliseconds. Resource readings and `sampledAt` are null before measurement. Samples refresh approximately every ten seconds; reads do not refresh their timestamp. Disk means the configured repository filesystem. Its percentage is `used / (used + available)`, excluding Linux-reserved blocks; no available space means 100%.
- `storage` is the same cached safety snapshot returned by `/v1/health`, independent of model discovery. Its level is `normal`, `low_space`, or `blocked`; reasons distinguish `disk_capacity`, `measurement_unavailable`, and `unprotected_test_mode`. Byte counts and `sampled_at` are null until a valid measurement, and after measurement failure. Clients should display available GB and the actual reason; older cores without this field have unknown storage details. See [disk policy](storage.md) for unchanged thresholds.
- `runtime.ready` means Core is not stopping, storage is not blocked, and the local journal is writable. `runtime.configured` means at least 1 harness is configured. Neither verifies an external history upload, inference login or app onboarding. An installed core can run without repositories or harness accounts; new sessions return 409 until agent setup exists.
- Authenticated `GET /v1/ready` uses the same local readiness conditions, returning `{ "ready": true }` with 200 or `{ "ready": false }` with 503. It does not contact the external history API, create test records or require agent setup. Readiness is not evidence that remote history has caught up.
- Sessions are the latest 1,000 entries in this core's local registry, ordered by last recorded activity. `sessionCount` is the full local count. Saved-only external history and unrelated app/native processes are not included.
- Starting/resuming sessions are `queued`; running/interrupting/closing are `working`; idle or storage-paused sessions are `waiting`; closed sessions are `stopped`; lost/failed processes are `failed`. Unrecognized states stay `unknown`. An idle session is not assumed to be a completed task; its latest failed prompt stays `failed` and an uncertain prompt outcome stays `unknown`.
- Titles are deliberately generic, never derived from prompts. Only repository basenames are returned. Model names come from recorded native identity; missing values remain null. New records retain `timestamp_ms` inside the existing text record format; older records remain readable and unknown historical times stay null. No SQL migration is needed.
- Never return receipts, prompts, transcript text, native paths, process arguments, or credentials. This endpoint is a read-only summary, not session replay.
- Settings and updates are unsupported in this slice. Clients must not call update endpoints without an explicit `capabilities.updates: true`; unsupported settings controls remain disabled. Missing capabilities mean unsupported, not enabled.


## Passive display coverage

The TypeScript SDK exports `projectDashboardCoverage(snapshot, nowMs)` for a dashboard response already received by the app. It is a pure display helper: it does not fetch another snapshot, start an agent, read external history, or change any readiness, storage, or account state.

- The `sessions` view reports `totalLocal`, `shownLocal`, and `notShownLocal` separately. `reported_complete` means the returned distinct rows match the reported local registry count; `reported_capped` means the documented 1,000-row cap hides more local sessions. An unexpectedly shorter list is `reported_partial`, even if it shows zero rows. Missing or inconsistent counts/rows are not a reported empty registry. No result establishes completeness of saved-only history or proves a task finished. Do not recalculate full-registry agent counts from the displayed subset.
- `resourceSample` reports the source `sampledAtMs`, estimated `ageMs`, and per-metric `reportedPercent` independently. A measured zero stays zero; missing or invalid values stay null. If there is no valid sample timestamp, the helper exposes no measured percentages. `values` distinguishes all, partial, or no usable metrics, even when a sampling attempt was recent. A finite reported CPU percentage is not clamped to 100; the container CPU calculation is separate from the memory and disk ratios.
- The helper compares the supplied UI epoch-millisecond time with the **source** sample timestamp. The 30-second recent-sample window is a display convention (Core samples approximately every ten seconds), not a Core readiness threshold. Repeated HTTP reads do not reset the sample age. An invalid comparison clock or a sample from the future leaves age unknown; clock skew can affect estimated age. A stale sample retains its reported values as stale, not live. No coverage label verifies connectivity, inference availability, quota, spend, external persistence, or backup.
- Only the documented v1 summary is projected. The raw `dashboard()` response remains unchanged; the helper does not copy summary IDs, titles, prompts, or other payload text into the returned view.

## Metric history

Core no longer serves `GET /v1/metrics` (ADR 0232). When an external API is configured, Core uploads diagnostics. The managed website is documented as charting its uploaded `resources` in `cloudroom_metrics`: 30-second, 5-minute, 30-minute or 3-hour buckets for 1h, 24h, 7d or 30d, with CPU/memory averages and peaks, last bytes and agent counts, and `gap` over 30 seconds. The receiving service controls historical storage and aggregation; Core's dashboard reads only its cached live resource sample and does not verify that remote store.

- Live dashboard readings retain the percentage-only `resources` contract. Optional `resourceBytes` adds absolute capacity; `agents` supplies current full-registry counts; `terminals` gives `open` (running shells) and `lastActivity` (latest terminal input or output), which keeps a sandbox awake; `diskThresholds` exposes the actual configured warning/pause boundaries (null without disk protection). Older cores omit these fields.

Verify with `python3 tests/core_fixture.py` after building. It checks authentication, bounded results, resource sampling, old records, and secret exclusion. Run the consuming app against the real core as well as its fixtures.
