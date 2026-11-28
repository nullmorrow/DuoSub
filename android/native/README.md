# Android subtitle libraries

Windows / Python 3.12+ build of **libass 0.17.4**, **FreeType 2.15.0**,
**FriBidi 1.0.18**, and **HarfBuzz 15.0.0** for **arm64-v8a / Android API 30**.
Source URLs and SHA-256 hashes are pinned in `build_libass.py`; every cached or
downloaded archive is checked before extraction. Downloads use Windows `curl.exe`
with TLS certificate verification enabled. No MSYS, WSL, or global pip install is needed.
An installed Visual Studio C++ Build Tools toolchain is needed for FriBidi's
Windows Unicode-table generators. Meson activates its environment automatically;
the Android libraries themselves are compiled exclusively with NDK clang.
The script applies one build-system correction to FriBidi 1.0.18:
`gen.tab/meson.build` probes headers with `meson.get_compiler('c', native: true)`
for its Windows generators, rather than probing Android headers. The original
archive stays hash-verified and unchanged; no library algorithms are patched.

```powershell
python android/native/build_libass.py --sdk $env:ANDROID_SDK_ROOT --link-smoke
```

Alternatively set `ANDROID_SDK_ROOT` / `ANDROID_HOME`, or put `sdk.dir=...` in
ignored `android/local.properties` (forward slashes or Android Studio's escaped
backslashes are accepted). Set `--ndk` / `ANDROID_NDK_HOME` / `ANDROID_NDK_ROOT`
to select an NDK directly, or `--ndk-version` to select a side-by-side SDK NDK.
Without a version, the highest installed numeric version is used. `--ninja` can
select Ninja; otherwise the script uses SDK CMake's Ninja, PATH, or an isolated
pip installation. `--jobs N` controls parallel compilation (default: at most 8).

The script creates its Meson/pkgconf virtual environment, verified downloads,
sources, generated cross file, and resumable per-library build trees under
`android/native/build/`. It installs headers and `libass.a`, `libfreetype.a`,
`libfribidi.a`, `libharfbuzz.a` under `android/native/prebuilt/arm64-v8a/{include,lib}`.
Both directories are ignored by Git. Rerun the same command after an interruption;
completed compilation is reused, and an interrupted extraction is retried. A
checksum mismatch stops the build; replace the offending local archive only after
checking its provenance. No automatic recursive cleanup is performed.
Meson uses target prefix `/` with a Windows `DESTDIR`; pkgconf's isolated library
directory and sysroot resolve dependencies from this staging area, never host libraries.

FreeType uses its internal zlib and disables PNG, Brotli, bzip2, and HarfBuzz.
HarfBuzz enables the FreeType backend after FreeType is installed, avoiding a
circular dependency; GLib, ICU, Cairo, subsetting, raster/vector/GPU libraries,
tools, and tests are disabled. libass disables system font providers, libunibreak,
and assembly. The app must supply font files (`ass_add_font`) and select
`ASS_FONTPROVIDER_NONE`; there is no Fontconfig or system-font discovery.

Every build checks **all archive members** with NDK `llvm-readelf` for AArch64.
`--link-smoke` also compiles C API calls to `ass_library_init`, `ass_renderer_init`,
and `ass_set_fonts` and links an Android executable; it cannot run on Windows.
The smoke linker uses NDK clang++, `-static-libstdc++`, grouped static archives,
and `-lm`. Follow the same dependency order/runtime choice when integrating JNI.
`--verify-only --link-smoke` repeats these checks without building. Logs, member
headers, and the latest successful summary are under `build/logs/`; the smoke
source, object, and executable are under `build/smoke/`.

## Sources and licenses

The dependency releases were selected from the upstream release pages on
2026-11-04; libass stays at the desktop renderer's approved version.

| Library | Upstream | License / source file |
| --- | --- | --- |
| libass 0.17.4 | [release](https://github.com/libass/libass/releases/tag/0.17.4) | ISC (`COPYING`) |
| FreeType 2.15.0 | [release directory](https://download.savannah.gnu.org/releases/freetype/) | FreeType License, FTL (`docs/FTL.TXT`; dual-license overview `LICENSE.TXT`) |
| FriBidi 1.0.18 | [release](https://github.com/fribidi/fribidi/releases/tag/v1.0.18) | LGPL-2.1-or-later (`COPYING`) |
| HarfBuzz 15.0.0 | [release](https://github.com/harfbuzz/harfbuzz/releases/tag/15.0.0) | MIT (`COPYING`) |

GitHub asset digests supply the three GitHub hashes; the FreeType hash pins the
TLS-downloaded Savannah release bytes. Preserve the license texts and source
availability when distributing binaries. FTL requires attribution; static
FriBidi distribution also requires LGPL compliance, including the materials
needed to relink with a modified library. This build alone does not complete an
APK's distribution obligations. See also [the project notices](../../docs/THIRD_PARTY.md).
