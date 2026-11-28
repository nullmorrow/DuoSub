"""Build the pinned Android API 30 / arm64-v8a subtitle libraries on Windows."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import time
import venv

ROOT = Path(__file__).resolve().parent
BUILD = ROOT / 'build'
PREFIX = ROOT / 'prebuilt' / 'arm64-v8a'
# GitHub release-asset SHA-256 digests, except FreeType (upstream Savannah tarball).
SOURCES = {
    'freetype': ('2.15.0', 'https://download.savannah.gnu.org/releases/freetype/freetype-2.15.0.tar.xz',
                 '93cd47eb719c325107f2d3cf087d06299e944c3b48a40b55537302304dea1dd5'),
    'fribidi': ('1.0.18', 'https://github.com/fribidi/fribidi/releases/download/v1.0.18/fribidi-1.0.18.tar.xz',
                '1de5e8073d035388b71d0b2d452b1da1f8caeea8a7702997b401fe1b6250727f'),
    'harfbuzz': ('15.0.0', 'https://github.com/harfbuzz/harfbuzz/releases/download/15.0.0/harfbuzz-15.0.0.tar.xz',
                 '968536e9abd782f07f7954044c0c4020199fcdd39b41d221ec42d2a3be4a44df'),
    'libass': ('0.17.4', 'https://github.com/libass/libass/releases/download/0.17.4/libass-0.17.4.tar.xz',
               '78f1179b838d025e9c26e8fef33f8092f65611444ffa1bfc0cfac6a33511a05a'),
}
TOOLS = {'meson': '1.12.1', 'pkgconf': '3.0.7.post0'}
OPTIONS = {
    'freetype': ['brotli=disabled', 'bzip2=disabled', 'png=disabled', 'harfbuzz=disabled',
                 'zlib=internal', 'tests=disabled', 'hvf=disabled'],
    'fribidi': ['docs=false', 'bin=false', 'tests=false'],
    'harfbuzz': ['freetype=enabled', 'glib=disabled', 'gobject=disabled', 'icu=disabled',
                 'cairo=disabled', 'chafa=disabled', 'png=disabled', 'zlib=disabled',
                 'graphite2=disabled', 'tests=disabled', 'docs=disabled',
                 'introspection=disabled', 'utilities=disabled', 'subset=disabled',
                 'raster=disabled', 'vector=disabled', 'gpu=disabled', 'gpu_demo=disabled'],
    'libass': ['fontconfig=disabled', 'directwrite=disabled', 'coretext=disabled',
               'require-system-font-provider=false', 'asm=enabled', 'libunibreak=disabled',
               'test=disabled', 'compare=disabled', 'profile=disabled', 'fuzz=disabled',
               'checkasm=disabled'],
}


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8', newline='\n')


def run(command: list, log: Path, env: dict | None = None) -> str:
    """Keep original tool output in a UTF-8 log and close/wait for owned processes."""
    command = [str(arg) for arg in command]
    print('+ ' + subprocess.list2cmdline(command), flush=True)
    with log.open('a', encoding='utf-8', newline='\n') as output:
        output.write('+ ' + subprocess.list2cmdline(command) + '\n')
        output.flush()
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              env=env, text=True, encoding='utf-8', errors='replace') as proc:
            lines = []
            try:
                for line in proc.stdout:
                    lines.append(line)
                    output.write(line)
                    print(line, end='', flush=True)
                code = proc.wait()
            except BaseException:
                proc.terminate()
                proc.wait()
                raise
        if code:
            raise RuntimeError(f'Command failed ({code}); see {log}')
    return ''.join(lines)


def properties() -> dict[str, str]:
    path = ROOT.parent / 'local.properties'
    result = {}
    if path.exists():
        for line in path.read_text(encoding='utf-8-sig').splitlines():
            if line.strip() and not line.lstrip().startswith(('#', '!')) and '=' in line:
                key, value = line.split('=', 1)
                # Android Studio writes Java-properties escaped drive letters/backslashes.
                result[key.strip()] = re.sub(r'\\([\\:= ])', r'\1', value.strip())
    return result


def newest(directory: Path) -> Path | None:
    if not directory.is_dir():
        return None
    versions = [p for p in directory.iterdir() if p.is_dir() and re.fullmatch(r'\d+(?:\.\d+)*', p.name)]
    return max(versions, key=lambda p: tuple(map(int, p.name.split('.'))), default=None)


def toolchain(args: argparse.Namespace) -> tuple[Path, Path | None]:
    local = properties()
    sdk_value = args.sdk or os.environ.get('ANDROID_SDK_ROOT') or os.environ.get('ANDROID_HOME') or local.get('sdk.dir')
    sdk = Path(sdk_value).expanduser().resolve() if sdk_value else None
    ndk_value = args.ndk or os.environ.get('ANDROID_NDK_HOME') or os.environ.get('ANDROID_NDK_ROOT') or local.get('ndk.dir')
    ndk = Path(ndk_value).expanduser().resolve() if ndk_value else None
    if ndk is None and sdk:
        ndk = sdk / 'ndk' / args.ndk_version if args.ndk_version else newest(sdk / 'ndk')
    if ndk is None:
        raise ValueError('Set --ndk / ANDROID_NDK_HOME, or --sdk / ANDROID_SDK_ROOT / android/local.properties sdk.dir')
    binary = ndk / 'toolchains/llvm/prebuilt/windows-x86_64/bin'
    for name in ('clang.exe', 'clang++.exe', 'llvm-ar.exe', 'llvm-strip.exe', 'llvm-readelf.exe'):
        if not (binary / name).is_file():
            raise ValueError(f'Missing NDK tool: {binary / name}')
    ninja = Path(args.ninja).resolve() if args.ninja else None
    if ninja is None and sdk:
        cmake = newest(sdk / 'cmake')
        if cmake and (cmake / 'bin/ninja.exe').is_file():
            ninja = cmake / 'bin/ninja.exe'
    if ninja is None and shutil.which('ninja'):
        ninja = Path(shutil.which('ninja'))
    return binary, ninja


def source(name: str, log: Path) -> Path:
    version, url, digest = SOURCES[name]
    archive = BUILD / 'downloads' / url.rsplit('/', 1)[1]
    archive.parent.mkdir(parents=True, exist_ok=True)
    if not archive.exists():
        partial = archive.with_suffix(archive.suffix + '.part')
        # Windows curl uses the system trust store. Never disable TLS verification.
        run(['curl.exe', '--fail', '--location', '--proto', '=https', '--proto-redir', '=https',
             '--connect-timeout', '30', '--max-time', '300', '--output', partial, url], log)
        actual = hashlib.sha256(partial.read_bytes()).hexdigest()
        if actual != digest:
            raise ValueError(f'SHA-256 mismatch for {name}: {actual}; expected {digest}')
        partial.replace(archive)
    actual = hashlib.sha256(archive.read_bytes()).hexdigest()
    if actual != digest:
        raise ValueError(f'SHA-256 mismatch for cached {archive.name}: {actual}; expected {digest}')
    print(f'Verified {archive.name}: {actual}', flush=True)
    destination = BUILD / 'sources' / f'{name}-{version}'
    marker = destination / '.duosub-extracted-sha256'
    if not marker.exists() or marker.read_text(encoding='utf-8').strip() != digest:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(archive) as tar:
            # Enforce the source root; Python's data filter also confines link targets.
            for member in tar.getmembers():
                parts = Path(member.name).parts
                if not parts or parts[0] != destination.name:
                    raise ValueError(f'Unexpected archive member: {member.name}')
            tar.extractall(destination.parent, filter='data')
        write_text(marker, digest + '\n')
    if name == 'fribidi':
        # 1.0.18 probes Android headers for generators that run on Windows.
        # Query the native compiler instead (e.g. MSVC has no strings.h).
        meson_file = destination / 'gen.tab/meson.build'
        data = meson_file.read_bytes()
        old = b"native_cc = meson.get_compiler('c')"
        new = b"native_cc = meson.get_compiler('c', native: true)"
        if old in data:
            meson_file.write_bytes(data.replace(old, new, 1))
        elif new not in data:
            raise ValueError('Unexpected FriBidi native compiler probe; review the pinned source')
    return destination


def verify(binary: Path, log: Path) -> dict:
    counts = {}
    evidence = []
    for archive in ('libass.a', 'libfreetype.a', 'libfribidi.a', 'libharfbuzz.a'):
        path = PREFIX / 'lib' / archive
        result = subprocess.run([str(binary / 'llvm-readelf.exe'), '-h', str(path)],
                                capture_output=True, text=True, encoding='utf-8', check=True)
        evidence.append(result.stdout)
        machines = re.findall(r'Machine:\s+([^\r\n]+)', result.stdout)
        if not machines or any(machine.strip() != 'AArch64' for machine in machines):
            raise ValueError(f'{archive} contains missing/non-AArch64 objects: {set(machines)}')
        counts[archive] = {'objects': len(machines), 'bytes': path.stat().st_size}
        if archive == 'libass.a':
            members = run([binary / 'llvm-ar.exe', 't', path], log)
            write_text(log.parent / 'libass-members.txt', members)
            assembly = [member for member in members.splitlines() if member.startswith('aarch64_') and member.endswith('.S.o')]
            expected = {'aarch64_' + name + '.S.o' for name in ('asm', 'be_blur', 'blend_bitmaps', 'blur', 'rasterizer')}
            if not expected.issubset(assembly):
                raise ValueError(f'libass.a is missing AArch64 assembly objects: {expected - set(assembly)}')
            counts[archive]['assembly_objects'] = assembly
        print(f'{archive}: {len(machines)} AArch64 objects, {path.stat().st_size} bytes', flush=True)
    write_text(log.parent / 'architecture.txt', '\n'.join(evidence))
    return counts


def link_smoke(binary: Path, log: Path) -> None:
    smoke = BUILD / 'smoke'
    smoke.mkdir(exist_ok=True)
    code = smoke / 'smoke.c'
    write_text(code, '#include <ass/ass.h>\nint main(void) {\n'
               '  ASS_Library *library = ass_library_init();\n'
               '  if (!library) return 1;\n'
               '  ASS_Renderer *renderer = ass_renderer_init(library);\n'
               '  if (!renderer) { ass_library_done(library); return 2; }\n'
               '  ass_set_fonts(renderer, 0, "sans-serif", ASS_FONTPROVIDER_NONE, 0, 1);\n'
               '  ass_renderer_done(renderer);\n  ass_library_done(library);\n  return 0;\n}\n')
    run([binary / 'clang.exe', '--target=aarch64-linux-android30', '-I', PREFIX / 'include',
         '-c', code, '-o', smoke / 'smoke.o'], log)
    run([binary / 'clang++.exe', '--target=aarch64-linux-android30', '-static-libstdc++',
         smoke / 'smoke.o', '-Wl,--start-group',
         *[PREFIX / 'lib' / name for name in ('libass.a', 'libharfbuzz.a', 'libfreetype.a', 'libfribidi.a')],
         '-Wl,--end-group', '-lm', '-o', smoke / 'smoke'], log)
    run([binary / 'llvm-readelf.exe', '-h', '-d', smoke / 'smoke'], log)
    print('Link smoke passed (Android executable; not run on Windows).', flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sdk', help='Android SDK directory')
    parser.add_argument('--ndk', help='Android NDK directory (overrides SDK discovery)')
    parser.add_argument('--ndk-version', help='SDK side-by-side NDK version (default: highest installed)')
    parser.add_argument('--ninja', help='Ninja executable (default: SDK CMake, PATH, then isolated pip)')
    parser.add_argument('--jobs', type=int, default=min(os.cpu_count() or 2, 8))
    parser.add_argument('--link-smoke', action='store_true', help='Also compile/link the C API smoke program')
    parser.add_argument('--verify-only', action='store_true', help='Inspect existing archives without building')
    args = parser.parse_args()
    if os.name != 'nt' or args.jobs < 1:
        parser.error('This script requires Windows and --jobs >= 1')
    BUILD.mkdir(parents=True, exist_ok=True)
    logs = BUILD / 'logs'
    logs.mkdir(exist_ok=True)
    log = logs / (time.strftime('%Y%m%dT%H%M%S') + '.txt')
    started = time.monotonic()
    binary, ninja = toolchain(args)
    if not args.verify_only:
        python = BUILD / 'venv/Scripts/python.exe'
        if not python.exists():
            venv.EnvBuilder(with_pip=True).create(BUILD / 'venv')
        requirements = [f'{name}=={version}' for name, version in TOOLS.items()]
        if ninja is None:
            requirements.append('ninja==1.13.2')
        run([python, '-m', 'pip', 'install', '--disable-pip-version-check', *requirements], log)
        scripts = python.parent
        ninja = ninja or scripts / 'ninja.exe'
        if not ninja.is_file():
            raise ValueError(f'Missing Ninja: {ninja}')
        pkgconf = scripts / 'pkgconf.exe'
        if not pkgconf.is_file():
            raise ValueError(f'Missing pkgconf: {pkgconf}')
        values = {'CLANG': binary / 'clang.exe', 'CLANG_CPP': binary / 'clang++.exe',
                  'AR': binary / 'llvm-ar.exe', 'STRIP': binary / 'llvm-strip.exe', 'PKGCONF': pkgconf}
        cross = (ROOT / 'cross/android-arm64.ini.in').read_text(encoding='utf-8')
        for key, value in values.items():
            cross = cross.replace('@' + key + '@', "'" + value.as_posix().replace("'", "\\'") + "'")
        cross_file = BUILD / 'android-arm64.ini'
        write_text(cross_file, cross)
        env = os.environ.copy()
        env.update({'PATH': str(scripts) + os.pathsep + env.get('PATH', ''),
                    'NINJA': str(ninja), 'PYTHONUTF8': '1',
                    'PKG_CONFIG_PATH': '', 'PKG_CONFIG_LIBDIR': (PREFIX / 'lib/pkgconfig').as_posix(),
                    'PKG_CONFIG_SYSROOT_DIR': PREFIX.as_posix()})
        # Different toolchains get separate build trees; never reuse incompatible objects.
        fingerprint = hashlib.sha256(cross.encode('utf-8')).hexdigest()[:12]
        for name, (version, _, _) in SOURCES.items():
            print(f'=== {name} {version} ===', flush=True)
            src = source(name, log)
            tree = BUILD / 'meson' / fingerprint / name
            command = [python, '-m', 'mesonbuild.mesonmain', 'setup', tree, src,
                       '--cross-file', cross_file, '--prefix', '/', '--libdir', 'lib',
                       '--buildtype', 'release', '--default-library', 'static', '--wrap-mode=nofallback',
                       '-Dauto_features=disabled', *['-D' + option for option in OPTIONS[name]]]
            if (tree / 'meson-private/coredata.dat').exists():
                command.append('--reconfigure')
            run(command, log, env)
            # Meson reactivates the detected native MSVC environment for FriBidi's
            # Windows table generators; invoking Ninja directly loses that setup.
            run([python, '-m', 'mesonbuild.mesonmain', 'compile', '-C', tree, '-j', args.jobs], log, env)
            run([python, '-m', 'mesonbuild.mesonmain', 'install', '-C', tree,
                 '--destdir', PREFIX, '--no-rebuild'], log, env)
    counts = verify(binary, log)
    if args.link_smoke:
        link_smoke(binary, log)
    result = {'versions': {name: data[0] for name, data in SOURCES.items()},
              'api': 30, 'abi': 'arm64-v8a', 'archives': counts,
              'elapsed_seconds': round(time.monotonic() - started, 3),
              'link_smoke': 'passed' if args.link_smoke else 'not_run', 'log': str(log)}
    write_text(logs / 'result.json', json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2), flush=True)
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f'Build stopped: {error}\nRerun the same command to resume; logs: {BUILD / "logs"}', file=sys.stderr)
        raise SystemExit(1)
