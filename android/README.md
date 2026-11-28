# DuoSub tablet · Stage 0

This prototype plays a local 8-bit preview video with the desktop preview ASS
and supplied fonts. It targets Android 11+ and arm64-v8a. The launcher label is
`DuoSub 平板`. The launcher now opens pairing or the paired PC's episode list.

## S6 companion client

Enter the PC address and six-digit code from DuoSub's tablet connection dialog.
The episode list polls preview state every two seconds. Tap an episode title or
status to open the basic local/streaming player. Generate and download buttons
use the paired PC. Long-press the episode-list title to open the Stage 0 player
and benchmark described below. That activity has no exported entry point.

Settings select removable SD storage or internal app storage and show free bytes.
Android's mounted `getExternalFilesDirs(null)` volumes are inspected with
`Environment.isExternalStorageRemovable`. SD is the default when available.
Files live in `videos/<URL-encoded-project>/<URL-encoded-episode>.mp4`, with
`.mp4.part` and `.mp4.json` recording ETag and total size. Downloads resume with
Range/If-Range, restart when ETag changes, and publish only after exact-size
validation. Changing location asks to move existing episodes. Cancel preserves
the previous location. A private move journal is retried on the next episode-list
refresh. Each file is copied, flushed, SHA-256 checked, renamed and only then
removed from its old location. Interrupted copies can be repeated. Uninstalling
the app removes these app-owned videos. Skip buttons use the selected 5/10 seconds.

Tokens use MODE_PRIVATE SharedPreferences, with backup disabled, to avoid an
additional cryptography dependency. They are not hardware-encrypted. Unpairing
forgets the local token. Revoking access on the PC uses its paired-device list.
Network security config permits cleartext because a dynamic PC address cannot be
listed statically. All app HTTP and Media3 traffic shares TabletClient, which
resolves pairing addresses to a numeric private/link-local LAN IP, rejects public
and loopback addresses and all redirects, and sends bearer credentials only to
that paired address. Pairing is the sole unauthenticated request. There is no
discovery or external service. HTTP provides no transport encryption on the LAN.

Entering playback fetches the full `/v1/subtitle` snapshot and hash-validated fonts
(64 MiB per font, 512 MiB per snapshot) before starting video and the existing
frame-synchronized libass overlay. S7 adds editing and live subtitle polling.
JVM tests use real loopback HTTP sockets through a test-only direct address.
Device UI, Android 11 storage removal/reinsertion, interruption during actual
SD writes, large videos, font-size limits and real LAN playback require tablet
acceptance. Host unit tests do not measure those device behaviors.

## Build

Install JDK 21, Android SDK platform 36, build-tools 36.1.0, NDK
30.0.16248370 and SDK CMake 4.1.2. Build the pinned native dependencies first
as described in [native/README.md](native/README.md). Existing outputs in
`native/prebuilt/arm64-v8a` are reused.

In PowerShell, set paths for your machine and create the ignored SDK file.

```powershell
cd android
$env:JAVA_HOME = '<your JDK 21 directory>'
$env:GRADLE_USER_HOME = '<your Gradle cache directory>'
# Use forward slashes in the SDK path.
$sdkDirectory = '<your SDK directory>'
$sdkProperty = 'sdk.dir=' + $sdkDirectory.Replace(':', '\:')
[IO.File]::WriteAllText((Join-Path $PWD 'local.properties'), $sdkProperty, [Text.UTF8Encoding]::new($false))
.\gradlew.bat assembleDebug
.\gradlew.bat testDebugUnitTest
```

The wrapper pins Gradle 9.8.2. Its `gradle/wrapper/gradle-wrapper.jar` is not
committed (the repository admits no binary archives); in a fresh checkout create
it once with an installed Gradle: `gradle wrapper --gradle-version 9.8.2`.
AGP 9.5.0 provides built-in Kotlin. Java and
Kotlin bytecode target 17. The project enables AGP's `android.overridePathCheck`
because the development root contains Chinese characters. AGP prints an
experimental-option warning. No machine paths belong in committed sources.

The default debug key signs `app/build/outputs/apk/debug/app-debug.apk`.
Install it with a connected, authorized device.

```powershell
adb install -r app/build/outputs/apk/debug/app-debug.apk
```

Alternatively, copy the APK to the tablet, open it in the file manager and
allow that file manager to install apps when Android prompts. Reinstalling
with the same debug key retains private files and picker permissions.

## Use

1. Copy the aligned preview MP4, the DuoSub preview ASS and its font folder
   to the tablet. Pick them using **Video**, **ASS**, and **Fonts folder**.
   Android's document picker grants persisted read access. Fonts are copied
   recursively into app-private storage. Supported extensions are TTF, OTF,
   TTC and OTC. Replacing the selection retains earlier font copies until
   Android clears application storage or the application is uninstalled.
2. Tap the picture to play/pause. Drag the bottom seek bar to seek. Long-press
   the picture to toggle the statistics line. Playback pauses in background.
   The last selections reopen on launch, with video initially paused.
3. **Run benchmark** accepts comma-separated ranges in seconds, such as
   `60-70,120-130`. Playback pauses. Each range is rendered offscreen at
   1920×1080 at every 1/24 second, using integer millisecond timestamps
   calculated from the frame index. The result gives sample count and
   average, nearest-rank p95 and maximum milliseconds. Cancel stops after
   the current libass call. Font setup is excluded, initial glyph cache
   population is included. Video dimensions and pixel aspect are reused.

The stats line uses the last five seconds of libass calls and reports
calls/second, average/p95/maximum render time, ExoPlayer rendered/dropped
video counters, decoder name and Android's hardware-decoder classification.
Video counters are cumulative for the current decoder. Offscreen benchmark
results do not measure video decode, overlay upload or display composition.

SAF input limits are 16 MiB per ASS, 64 MiB per font, 512 MiB per font
selection and fewer than 16 nested folder levels. Errors appear beside the
picker buttons. Clear and reselect files if Android revokes access.

`SubtitleRenderer`, `SubtitleOverlayView` and `FrameSubtitleSync` are separate
components for the later client. JNI is confined to one subtitle thread.
Frame metadata supplies media timestamps and monotonic display deadlines.
While paused or seeking, player position requests a refresh. The same fitted
video rectangle sizes both the video surface and subtitle bitmap. Unchanged
libass images skip bitmap clearing/composition and view invalidation.
Software view drawing serializes bitmap consumption, allowing two reusable
bitmaps without concurrent GPU access to recycled pixel data.

## Stage 0 device gate

Run the acceptance in [docs/TABLET.md, section 7](../docs/TABLET.md) on the
Galaxy Tab A8. Check the ten densest segments, dropped video frames below
1%, same-frame subtitle positions within 2 px at 1920×1080, and temperature
after 20 minutes. Host builds and JVM tests cannot establish these results.
Also check SAF cancellation, permission persistence, seeking, long-press,
background/foreground, close during benchmark, and non-square-pixel video.

Native licenses and relinking/source-distribution requirements are described
in [native/README.md](native/README.md) and [THIRD_PARTY.md](../docs/THIRD_PARTY.md).
Complete those distribution requirements before distributing an APK publicly.
