# AVmedia Studio UI/Workflow Redesign

## Product direction

Use the interaction patterns of MDCz and MoviePilot as references, without copying their implementation or coupling AVmedia to either project.

- MDCz reference: task submission, task queue/history, per-task progress, logs, terminal states, retry visibility.
- MoviePilot reference: clear domain navigation, independent directory/rule configuration, preview-before-execution, explicit organize modes, media-server integration.
- AVmedia remains an independent application. Its existing Guangya, TTD, MDCz, FFmpeg and Emby integrations remain adapters behind AVmedia APIs.

## Information architecture

1. Dashboard
   - Service health cards: Guangya, TTD, MDCz, FFmpeg, Emby.
   - Media inventory: staging STRM, final STRM, NFO, posters, invalid STRM.
   - Recent tasks and failures.
2. Cloud organize
   - Multiple Guangya source directories and one archive target.
   - Naming/classification rules, small-file policy and dry-run preview.
   - Preview table with source, detected code, classification, destination and reason.
   - Explicit confirm before moving or recycling cloud files.
3. STRM generation
   - Guangya source selection (organized root or explicitly selected folders).
   - TTD source/mode and local staging output path.
   - Incremental sync and full resync are separate explicit modes.
   - Show before/after inventory and manifest verification.
4. STRM organize & scrape
   - Independently selectable local source directory and final destination directory.
   - Modes: incremental, full refresh, missing metadata only, posters only, NFO only.
   - Scope: all, coded only, uncoded only.
   - Layout: classify into coded/uncoded folders or preserve relative paths.
   - Preview counts, conflicts, existing metadata, path validation and estimated actions.
   - Coded items go through MDCz; uncoded items go through FFmpeg; Emby refresh is a separately visible final action.
5. Task center
   - Queue/running/completed/failed/interrupted tabs.
   - Task detail: immutable submitted parameters, stage timeline, per-file events, logs, result summary.
   - Retry/resume must never resubmit an unconfirmed external MDCz/TTD task.
6. Service settings
   - Separate cards for Guangya, TTD, MDCz, FFmpeg and Emby.
   - Connection test, credential state, container path mapping and actionable error messages.
7. Scheduler
   - Separate schedules for cloud organization, STRM sync and local metadata completion.

## STRM organize & scrape contract

The task request must carry a validated, immutable snapshot of:
- source_dir
- target_dir
- mode: incremental | full | missing_metadata | poster_only | nfo_only
- scope: all | coded | uncoded
- layout: classify | preserve
- overwrite_metadata
- refresh_emby

The server must not silently substitute global defaults for missing per-task paths. Validate absolute paths, existence, readable source, writable target, and reject equal or nested source/target paths where the operation would recurse or overwrite its input.

Default safety behavior:
- Never delete source STRM files.
- Publish/copy atomically; preserve source until destination verification succeeds.
- Do not overwrite metadata unless the selected mode and explicit confirmation permit it.
- Keep a per-task result manifest and report per-file success, skip and error counts.
- Emby refresh is sent only after output verification; report request accepted separately from scan completed.

## Implementation sequence

1. Replace the current single-page workflow layout with domain navigation and independent pages while preserving existing APIs during migration.
2. Add task-scoped STRM path/mode request schema and backend orchestration; do not mutate the global configuration to execute a task.
3. Add dry-run preview and path/mapping validation.
4. Connect the page to existing task progress/history APIs; add per-task parameter snapshots and clear status semantics.
5. Add automated tests for path validation, all mode/scope combinations, preservation of source files, metadata overwrite behavior, task history and Emby refresh gating.
6. Run backend tests, frontend syntax/build checks, then publish a test image only after the suite passes.

## Acceptance criteria

- User can select source and target independently in the STRM page.
- User can choose incremental/full and coded/uncoded/all without relying on hidden global settings.
- Preview reflects the exact immutable parameters later used by execution.
- A full run does not accidentally mean full TTD resync.
- No source STRM is deleted by the organizer.
- Per-task result counters reconcile: processed = success + skipped + errors.
- The task center exposes the submitted paths, strategy, progress, logs and final result.
- Existing cloud-organize and TTD workflows continue to work.
