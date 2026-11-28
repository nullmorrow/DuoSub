# DuoSub tablet protocol v1

S4 defines the Qt-free PC transport. Qt integration and the Android client are
separate batches. This is a private LAN HTTP/1.1 service, not an Internet API.
Default bind is `0.0.0.0:47321`; both host and port are configurable (port 0 is
useful in tests). There is no discovery, TLS, cloud relay or automatic firewall
configuration. Enable only on a trusted private network. Tokens and subtitle
content are sent over the LAN in cleartext.

## Lifecycle and credentials

`TabletServer(backend, pairing, host=..., port=..., backend_timeout=10.0)` exposes
`start()`, `stop()` and `address`. Start enables pairing and binds the socket;
stop disables access, closes listening/client sockets and joins owned threads.
Both are idempotent. A fresh six-digit code is generated on each disabled-to-enabled
transition and immediately after successful pairing. The code is only exposed to
the local application via `PairingStore.code`, never over HTTP.

POST `/v1/pair`, without authorization:

```json
{"code":"123456","device_name":"Galaxy Tab A8"}
```

200 response (opaque examples, not reusable credentials):

```json
{"token":"<opaque random token>","device_id":"<opaque device id>"}
```

Five wrong attempts globally lock pairing for 60 seconds, including correct codes.
The fifth failure returns 429; `Retry-After` is remaining seconds rounded UP.
Toggling off/on does not reset the in-memory attempt counter or lock. Lock state
does not survive process restart. The clock used for locking is monotonic.

All other requests, including video, fonts and HEAD, require exactly one header:

```http
Authorization: Bearer <token>
```

Tokens are random 256-bit values; only SHA-256 hashes, device IDs, device names
and Unix UTC `last_seen` times are stored in
`%LOCALAPPDATA%/DuoSub/tablet-devices.json` (non-Windows fallback:
`~/.local/share/DuoSub/tablet-devices.json`). Never place this file in a project
or the repository. Credential writes are atomic. Valid tokens are compared in
constant time, have no automatic expiry, and survive server/application restarts.
Last-seen persistence is throttled to once per 30 seconds per device.
The local UI uses `devices()` and `unpair(device_id)`; unpair immediately rejects
subsequent requests. Already-dispatched actions may complete. No remote unpair API
is provided. Disabled service requests return 503 if the socket is still open.

## General conventions

JSON is UTF-8. POST requires `Content-Type: application/json`, one Content-Length,
and an object body of at most 1 MiB. Chunked uploads are unsupported. Integers
in queries are nonnegative decimal numbers, at most 15 digits, with one occurrence
per key. Times are milliseconds. IDs are opaque strings; URL-encode path/query
components. Clients may long-poll subtitle revisions; legacy polling remains supported.
GET routes also support HEAD with identical headers and no response body.
JSON responses use `Cache-Control: no-store`. There are no CORS grants.

Errors have this envelope; backend messages must be safe to show to clients:

```json
{"error":{"code":"invalid_operation","message":"Cannot merge last group"}}
```

| HTTP | Code | Meaning |
| --- | --- | --- |
| 400 | invalid_request | Malformed JSON, invalid/missing fields or query |
| 401 | unauthorized / invalid_code | Missing/invalid token, or wrong pairing code |
| 404 | not_found | Unknown route, resource, or font outside the current snapshot |
| 409 | invalid_operation / video_unavailable | Edit conflict, unavailable/stale/unverified preview |
| 408 | request_timeout | Request I/O timed out |
| 413 | request_too_large / font_too_large | JSON >1 MiB or selected font >64 MiB |
| 415 | invalid_request | POST content type is not application/json |
| 416 | invalid_range | Invalid/unsatisfiable/multiple byte ranges |
| 429 | pairing_locked | Pairing lock; retry after the indicated number of seconds |
| 503 | disabled | Tablet connections switched off |
| 504 | backend_timeout | GUI dispatcher did not complete within its timeout |
| 500 | internal_error | Unexpected failure; details and local paths are withheld |

## State, episodes and media

GET `/v1/state`:

```json
{"project_name":"Example","episode_id":"EP01","revision":12}
```

Revision is an application-session monotonic integer. It must change whenever
subtitle/ownership/font state changes, including episode/project switches, even
if the new document has the same local edit revision. After PC restart, clients
must obtain a full subtitle snapshot before polling with `since` again.

GET `/v1/episodes`:

```json
{"episodes":[{"id":"EP01","title":"First","preview_video":{"status":"ready","size":919221460}},{"id":"EP02","title":"Second","preview_video":{"status":"generating","percent":42}},{"id":"EP03","title":"Third","preview_video":{"status":"none"}},{"id":"EP04","title":"Fourth","preview_video":{"status":"stale"}}]}
```

POST `/v1/episodes/EP01/open` with `{}` returns 200:

```json
{"ok":true,"revision":13,"message":"","select":null}
```

The backend commits focused input, automatically saves the current episode and
opens the requested episode using desktop paths. HTTP does not touch documents.

POST `/v1/episodes/EP01/preview-video` with `{}` uses local defaults, or accepts
`{"mode":"auto","size":"1080p","audio_track":1}`. Modes are auto/nvenc/cpu;
sizes are 1080p/720p; audio_track is the positive 1-based mpv audio ID. The backend
validates options using the S1 conventions, starts a background job, and returns
202 `{"ok":true,"revision":13,"message":"","select":null}` immediately.
Poll episodes for percent/status; do not hold the GUI dispatcher during encoding.

GET `/v1/episodes/EP01/video` streams the verified cached MP4. The backend must
reject none/generating/stale previews with 409. The server also rejects a sidecar
whose `verification.ok` is false. ETag is the quoted lowercase SHA-256 of the
exact S1 JSON sidecar bytes. Changes to the sidecar invalidate resumed downloads.

```http
Range: bytes=1000-1999
If-Range: "<sidecar sha256>"
```

Returns 206 with `Content-Range: bytes 1000-1999/<size>`, Content-Length, ETag,
`Accept-Ranges: bytes`, and `Content-Type: video/mp4`. First, middle, open-ended
and suffix ranges (`bytes=-1024`) are supported. End offsets beyond EOF are
clipped. Suffixes larger than the file return the entire file with 206. Empty
files have no satisfiable range. Multiple ranges, negative/zero suffixes,
start >= size and end < start return 416 with `Content-Range: bytes */<size>`.
A mismatching If-Range causes a full 200 response. Matching If-None-Match returns
304; clients must still authenticate. No Range gives 200 and the entire file.
File responses are private and require cache revalidation.

## Subtitle and font snapshots

GET `/v1/subtitle`, `/v1/subtitle?since=12`, or `/v1/subtitle?since=12&wait=25`:

```json
{"revision":13,"unchanged":false,"ass":"[Script Info]\nPlayResX: 1920\nPlayResY: 1080\n...","playres":[1920,1080],"owners":{"0":{"member":"m1","group":"g1","lane":"original","kind":"text"}},"fonts":[{"family_names":["Example Sans","Example Sans Alternate"],"sha256":"<64 lowercase hex digits>","size":23000000,"file_name":"Example.otf"}],"missing_fonts":[]}
```

`ass` is the exact preview ASS text, not a second export or reconstructed subtitle
format. A real episode is approximately 440 KB / 3000 events. The whole JSON
response is gzip-compressed when Accept-Encoding includes `gzip` with positive
quality; `gzip;q=0` disables compression. The response includes
`Content-Encoding: gzip` when compressed and `Vary: Accept-Encoding`.
ASS remains a UTF-8 JSON string after decompression.

`owners` keys are zero-based event indices in this ASS snapshot; values identify
the source member, group, lane and event kind as emitted by the preview pipeline.
They are not a new set of document identities. Lanes/kinds are backend-owned
opaque strings and must be preserved by the client.

A revision is published atomically only after its ASS text, owners, geometry input
and initial font resolution are complete. Preparation runs outside the GUI thread.
While a newer preview for the same episode session is being prepared, subtitle,
geometry and memo resolution continue using the previous published preview.
A slower older preparation cannot overwrite a newer one. Switching the episode
session or project immediately discards the previous preview and returns 409
`preview_pending` until the new session has a complete published preview.

Font families are resolved on a background thread after each preview build. Local font files are
preferred; a network drive that does not answer within 2 s is skipped for 60 s.
Fonts found on a network drive are served from a copy in the project's
`cache/tablet/fonts/` (refreshed when the source size or mtime changes), and that
copy stands in while the drive is offline.
A family with no reachable file is listed in `missing_fonts` instead of failing the
snapshot; the tablet renders it with its system CJK font. When a missing family is
found later, the revision increases so clients reload.

If `since` equals the current revision, return 200 (not HTTP 304):

```json
{"revision":13,"unchanged":true}
```

`wait` is an integer number of seconds from 0 to 25 (default 0), validated
with the other integer query rules even without `since`, but ignored without
`since`. When the revision still equals `since`, the HTTP worker waits without
GUI dispatch until publication, a switch, shutdown or timeout. A timeout returns
`unchanged:true`; a changed revision returns the normal snapshot (or 409
`preview_pending` during a switch). Authentication precedes the wait. Unpairing
rejects subsequent requests; an already authenticated wait may answer once more.
Both backend and server shutdown wake waiters before joining request threads.
Tablet operations rebuild the preview through the same 120 ms session debounce as
desktop edits. Do not bypass it: the debounce lets the GUI thread finish the edit
before the preview thread copies the document (starting the rebuild from the
operation crashed the application within a few dozen edits, 2026-11-10).

Font rules: the PC backend resolves actual files, picks ONE smallest matching
file per family and deduplicates by SHA-256. The transport defensively applies
the same smallest-per-family selection and merges family_names for equal hashes.
For example, if one family maps to a 162 MB TTC and a 23 MB OTF, choose the OTF
before applying the cap. Each selected file must be <=64 MiB (67,108,864 bytes),
matching Android's font limit; oversize selected files reject the snapshot with
413. Never silently truncate fonts. `file_name` is only a basename, never a path.
Each unique file appears once, with all of its requested family names.

GET `/v1/fonts/{sha256}` returns the exact current resolved font bytes as
application/octet-stream with a quoted hash ETag. It supports the same Range,
HEAD and conditional requests as video. Arbitrary paths and fonts not in the
current subtitle snapshot cannot be fetched. Clients cache by SHA-256; after an
episode switch a no-longer-current font may return 404 (refresh the snapshot).
The backend must keep snapshot asset files stable while they are being served.
Hashing and streaming run outside the GUI thread.

## Geometry, groups and reading candidates

GET `/v1/geometry?t=1234&span=100` asks for events intersecting
`[t, t + span]`, in ASS script coordinates, using the desktop LayoutIndex:

```json
{"revision":13,"events":[{"event_index":0,"member":"m1","lines":[[10,900,300,950]],"characters":[{"index":0,"box":[10,900,40,950]}]}]}
```

Boxes are `[left, top, right, bottom]`. Character indices are zero-based visible
character indices for that member, not UTF-8 byte offsets or ASS-tag offsets.
Clients discard geometry if its revision differs from the subtitle snapshot.
The backend owns desktop-compatible measurement and caching. `span=0` requests
only the current position. Windows up to 60000 ms are supported, and larger spans
are clamped to 60000 ms. A first window calculation can take several seconds,
without holding the GUI thread. Its per-event results remain cached even if the
HTTP request times out, so subsequent requests inside that window reuse them.
Overlapping windows calculate only uncached events. Event layout is reused across
revisions when script settings, styles, event layout fields and ownership are
unchanged. Changes to event start/end times alone do not invalidate layout.

GET `/v1/groups/g1`:

```json
{"gid":"g1","texts":{"original":"Example","translation":"Translation"},"hidden_fillers":[{"id":"f1","text":"uh"}],"flags":{"marked":true,"confirmed":false},"neighbours":{"previous":null,"next":"g2"},"mark_note":"Check reading"}
```

GET `/v1/readings/candidates?member=m1&a=0&b=2` uses a half-open visible-character
range (`a < b`), validated against the member by the backend:

```json
{"candidates":["れい"],"a":0,"b":2}
```

## Edits and memos

POST `/v1/ops`:

```json
{"op":"edit_text","args":{"gid":"g1","lane":"original","text":"Corrected"},"client_op_id":"tablet-operation-42"}
```

200 response:

```json
{"ok":true,"revision":14,"message":"","select":"g1"}
```

The transport validates the envelope, then dispatches op/args unchanged. The
backend validates supported operation names, arguments, scopes and applicability,
and invokes exactly one desktop undo operation. Invalid operations return a
safe ProtocolError (normally 400 or 409). Operation-specific names/argument
schemas are supplied by S5 alongside its desktop adapters; S4 deliberately does
not invent editor behavior. The backend receives authenticated `device_id`
separately (a body-supplied value is overwritten). It must use client_op_id to
avoid reapplying retries after ambiguous timeouts. A timeout is not proof that
an edit did not happen; retry the same ID, not a newly generated ID.

POST `/v1/memos` accepts 1..100 memos per request:

```json
{"memos":[{"client_memo_id":"tablet-memo-42","t_ms":12345,"gid":"g1","category":"读音","text":"Check this","shown_text":"Example / Translation","created":"2026-11-04T12:00:00Z"}]}
```

`gid` and `category` may be null or omitted. Text may be empty for category-only
memos. `shown_text` and `created` are retained as sent by the tablet; t_ms is a
nonnegative integer. The backend validates category, timestamp and content limits.

```json
{"ok":true,"revision":15,"accepted":["tablet-memo-42"],"duplicates":[]}
```

The backend MUST persist deduplication by (project identity, authenticated device
ID, client_memo_id) atomically with memo edits. Retries, duplicate IDs within a
batch, reconnects and PC restarts must not append a second note. Identical IDs
with changed payloads must not reapply the edit. Applied IDs remain deduplicated
even after undo, so retries cannot revive an undone edit. A batch is one undo
step. Resolution and note formatting follow TABLET.md section 4.3; HTTP performs
no group lookup or document mutation. Queue deletion on the tablet happens only
after accepted/duplicate acknowledgement. A failed or timed-out request retains
the queue and reuses IDs.

## Tablet crash diagnostics

POST `/v1/diagnostics` requires a paired token and an object containing `records`:

```json
{"records":[{"kind":"crash","created":"2026-11-10T03:00:00Z","text":"App version, device/OS, exit reason and stack only"}]}
```

Accept 1..8 records, each with exactly `kind`, `created` (ISO-8601 with timezone)
and `text` (string). Invalid fields return 400; more than 8 records or more than
262144 UTF-8 bytes of text in total return 413. The usual 1 MiB JSON limit also
applies. Success returns 200 `{"ok":true}` after UTF-8 files have been flushed to
the PC run-log folder. File names are generated exclusively on the PC using UTC:
`tablet-crash-yyyymmdd-HHMMSS[-n].txt`; exclusive creation prevents overwrites.
The first line is the authenticated device's paired name, followed by record time
and text. Client paths are never accepted. Records must contain no subtitles or
project content. The tablet retains pending records until a successful 2xx reply;
ambiguous failures can produce duplicate log files on retry.

The backend `diagnostics` action receives detached `records` and authenticated
`device_name`. It writes on the HTTP worker without GUI dispatch, document or
session access, and works with no episode open. This is an exception to the
GUI dispatch rule below; it must never request a session preview.

## Python Backend contract for S5

Implement `Backend.call(action, params, *, timeout)` from `remote/protocol.py`.
Optional `wait_revision(since, timeout)` returns the current revision after a
thread-safe condition wait, without Qt dispatch or document access. Notify after
complete preview publication, late-font republication, attach, and backend stop.
Optional `wake_revision_waiters()` releases current waits during server shutdown
without changing the revision. A stopped backend may raise 503 `disabled` from
its wait. Servers discover these methods with `getattr`;
backends with only `call` retain immediate polling responses.
Except for diagnostics above, all actions, including reads, go through one bounded GUI dispatcher. Return
fully detached JSON-compatible dicts or the frozen value containers below;
never return a document, a held document lock or a lazy iterator.

| action | params | result |
| --- | --- | --- |
| state | `{}` | state JSON |
| episodes | `{}` | episodes JSON |
| open_episode | episode_id, options `{}` | operation JSON |
| preview_video | episode_id, options | immediate operation JSON |
| video | episode_id | `VideoAsset(path, sidecar)` for a ready verified preview |
| subtitle | since (`-1` internally means full snapshot) | `SubtitleSnapshot(revision, ass_text, playres, owners, fonts)` |
| geometry | t_ms, span_ms | geometry JSON |
| group | gid | group JSON |
| reading_candidates | member, a, b | candidates JSON |
| ops | op, args, client_op_id, device_id | operation JSON |
| memos | memos, device_id | accepted/duplicates JSON |
| diagnostics | records, device_name | `{ "ok": true }` after log files are flushed (no GUI dispatch) |

Each `FontFile(family_names, path)` contains resolved local paths; only metadata
is exposed to clients. Font retrieval requests another detached subtitle snapshot
through the same backend so arbitrary files cannot be requested.

GUI dispatch waits must honour timeout and raise TimeoutError on expiry. Cancel
queued work that has not started; an already-running mutation completes atomically
and uses durable client IDs for retries. HTTP worker threads never take document
locks. Before stopping on the GUI thread, S5 must cancel/wake queued dispatches;
the GUI must never block joining threads that are themselves waiting for GUI
work. `stop()` closes sockets (including idle keepalive and interrupted uploads),
stops accepting requests and joins request threads. Its bound depends on the
Backend honouring its timeout; S4 cannot safely kill an arbitrary Python call.
Long-running generation/layout jobs must be scheduled using existing application
job mechanisms and detached snapshots, not synchronous GUI network operations.

## Validation boundaries

S4 tests use real loopback HTTP sockets and a fake Backend, not Qt documents or
Android. They cover authentication, rate-limit timing, persistent tokens/unpair,
Range/ETag, gzip, font deduplication/cap boundaries, dispatch/errors, durable memo
retry responsibilities and owned socket/thread shutdown. Real GUI marshalling,
atomic editor persistence, LAN/firewall behavior, tablet interoperability,
large/concurrent downloads and human UI acceptance remain S5+ checks.

## S5 desktop operation arguments (first batch)

Supported `op` names and `args`:

- `edit_text`: `gid`, `lane` (`original` / `translation`), `text`. Supply
  `member` for a group containing multiple members in that lane.
- `set_reading`: `member`, visible `a`, `b`, `reading`, optional `typed` (boolean,
  converts romaji and remembers input), `scope` (`only-here`, `episode`, `project`).
  Submit the expanded a/b range to apply a merged word reading.
- `no_ruby`: `member`, `a`, `b`; hides annotations inside the selected range,
  matching the desktop popup's hide action.
- `split`: `gid`, optional `jp_at` and `cn_at` visible cursor offsets.
- `merge`, `merge_previous`, `head_to_prev`, `tail_to_next`, `take_from_prev`,
  `take_from_next`, `hide_group`, `confirm`: `gid`.
- `restore_filler`: `gid`, comment `id` from `hidden_fillers` (also includes
  manually hidden fragments). `undo` and `redo` take an empty args object.

Reading-candidate responses also include the desktop `scope` and `ranges`
(previous/next with a/b and candidates). Expanding and restoring the popup range
are selection changes. Restore requests the original a/b again and creates no
undo step until a reading is applied, as on the desktop.

A scope span with `ann: null` (or no `ann`) has no current annotation. Its
`reading` may still be an analyzer suggestion; the word list must show the
unannotated label instead of presenting that suggestion as the current reading.
`set_reading` and `no_ruby` derive the edited group from the validated member;
their `select` response refers to that group even when the desktop previously
selected another group. An explicitly supplied conflicting `gid` is rejected.

`preview_pending` / `font_unavailable` return 409 while no current preview /
resolved font is available. Preview generation returns 202 immediately; poll
`/v1/episodes` for progress. Missing sources and stale previews return 409.
