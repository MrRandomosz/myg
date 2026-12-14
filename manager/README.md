# ATL WebOS manager and optional Root Edition (io.github.sarahahzub.webosatl)

A webOS developer app that runs Android apps with the Android Translation Layer (ATL) on TVs in developer mode. Root is not required for the manager or Android apps; the optional Root Edition adds a narrowly scoped Homebrew Channel supervisor. It carries an unpacked ATL runtime in its own folder and a manager. The manager turns each Android app
into its own developer app `io.github.sarahahzub.webosatl.app.<package>`, with its real icon, an ATL WebOS badge and
a "Starting <app>" splash; all apps share the runtime.

- `build/`: build scripts and the manager's sources (`build/manager/`).
- `xdgshim/`: the Wayland proxy between ATL and LG's compositor (its own README).
- `../native/`: the TV helpers (atlvdec, atlcbe, atlfix32, atlimg, atlglprobe).

## How it works

- `rt/` is the 32-bit ATL runtime, unpacked from a runtime image (`../runtime-build/`). In the internal package it
  is bundled in the manager app; in USB-first mode both the manager/Python bundle and the ART runtime are external.
  The tiny internal bootstrap extracts the verified manager bundle, links its tools into `bin/`, and later links `rt/`
  to the verified external runtime. Runtime programs use the fixed prefix `/tmp/atlnr/atl`, which `rt/AppRun` links
  to `rt/atl` (`/tmp` is shared with the app jail and writable).
- `bin/run` (`build/manager/runelf.c`) starts `bin/run.sh` (`build/manager/run`), which starts `nrmgr.py` (the web
  page on port 8792, protected by the PIN shown on the TV) and `nrui` (the TV window).
- On the page (phone or PC, same network) you add apps (upload or link: .apk, .apks, .xapk, .apkm), change per-app
  settings and performance profiles, search/filter the app library, view read-only CPU/RAM diagnostics, reinstall,
  move app data to USB and remove apps. Apps are installed with
  `luna-send-pub … appInstallService/dev/install`.
- At install the manager unpacks the native libraries and compiles the app's code (verify-only, plus hot startup
  methods from the APK's `assets/dexopt/baseline.prof` when present). This avoids much of the first-start interpreter
  and disk-work penalty. The space check counts the prepared output.
- Each app's `bin/run` is `atlvdec` (`../native/README.md`). Started by webOS it runs the app's `bin/run.sh`
  (`RUN_SH` in `nrmgr.py`): xdgshim, the hardware video helper, then ATL with the app's settings.
- GTK draws with the TV's GPU (`ATL_GL=lg`, GSK `ngl`). Hardware video goes to LG's video plane; GTK punches a real
  hole where a SurfaceView shows it (`XDGSHIM_HOLE=clear`).
- WebViews run on the TV's own web engine (`../native/atlcbe`, ATL's `android.webkit.CbeEngine`), for every app.
- Per-app settings: `<app>/run/settings.conf` (`DPAD=keys|mouse`, `DPADSCROLL=1|3|5`, `SOFTCURSOR=0|1`, `HWDEC=0|1`, `SKIA=0|1|gpu` (the "Drawing" row), `PROFILE=tv|phone|compat|custom` (manager label), `ENV_<NAME>=`),
  written by the page. The launcher reads the corresponding runtime settings; `PROFILE` records which preset is selected.
  Scroll distance applies to CH+/CH- and PgUp/PgDn.
  `build/manager/app-env.conf`: per-package switches the runtime cannot detect
  (empty now).
- Logs per app in `<app>/run/` (`nr.log`, `app.log`, `shim.log`, `vdec.log`, `cbe/`; the last 3 runs are kept). The
  page's "Get report" packs them with a summary; the "Extra logging" switch turns on debug logs for every start until it is turned off.

## Bundles

`bundleapk.py` merges `.apks` (SAI / bundletool), `.xapk` (APKPure) and `.apkm` into one APK before the install: the
base APK plus the `armeabi-v7a` split's `lib/*.so` and `assets/` (`.so` stored uncompressed and 4096-aligned).
Density and language splits are not merged (the base defaults are used). 64-bit-only bundles and `.aab` are refused
with a message. The merged APK is unsigned (ATL does not check signatures).

## USB storage

A FAT32, exFAT or NTFS stick that webOS mounts itself (`/tmp/usb/<dev>/<part>`, plugged in after the TV started) can
hold the complete manager/Python bundle, shared runtime, app APKs and completed ART caches in USB-first mode. Copy
`atl-manager32.tar.gz` + its checksum and `atl-runtime32.tar.gz` + its checksum into `<mount>/webosatl/` before
installing the small internal bootstrap IPK. The bootstrap extracts the manager bundle on first launch; the Storage
page installs the runtime bundle. The runtime bundle is flattened to
regular files/directories for Windows-compatible filesystems, checksum-verified, safely extracted and activated by
an atomic `rt/` symlink switch. The bootstrap manager IPK itself still installs internally through webOS; the Developer
Mode installer API has no external destination parameter. A small amount of internal storage remains required for
manager/wrapper registration, native libraries and generated cache data. LG's signed `build/jail_app.conf` + `.sig` (downloaded from
developer.lge.com, never edited) make the app jail mount the stick; every app carries the pair. The move copies,
verifies, switches and only then deletes the old copy, and leaves symlinks, so the app's paths don't change.
Mutable app state remains internal unless a specific move path is verified. A reinstall or manager update moves
stale prepared caches home first; `run.sh` refuses to start on a missing drive. USB-first runtime execution also needs
an executable mount; the optional Root Edition can attempt to enable `exec` on only the selected mount, and the manager
probes actual ARM binary execution before activation.

## Build

```
cd build
./build.sh <runtime32 .sqfs> <version> <out dir> [internal|usb-first]
```

Needs an aarch64 host with docker, squashfs-tools and the Debian trixie armel build container (`ATL32_CONTAINER`,
default `atl32-build`, image from `../runtime-build/build/32/Dockerfile`). The script:

1. unpacks the runtime and removes WebKitGTK, Mesa, GStreamer and unused libraries; swaps in FFmpeg built from source
   (`../runtime-build/build/32/ffmpeg/`: decoders only, and a libavformat with the players' demuxers; `FFMPEG_LIBS=<dir>`
   takes an earlier build);
2. replaces `/tmp/atl32` with `/tmp/atlnr` (same length) in the runtime files;
3. rebuilds the ART boot image for the new prefix (`bootimage.sh`) and installs `dex2oat-nr`;
4. patches `AppRun` (`patchapprun.py`);
5. builds the native helpers, `xdgshim`, `nrui` and `bin/run`, and checks xdgshim against its pinned sha256;
6. bundles python3 (`tools/mkpy3.sh`; the TV's may be missing or too old) with its stdlib as a `.pyc` zip (`pyz.py`);
7. writes the licence notices (`mklicenses.py`) and packs the IPK (`mkipk.py`, `mkhelper.py`).

`needed.py` fails the build if a library a shipped ELF links against is missing. Builds share `/tmp/atlnr/atl` and
the container paths: run one at a time. Internal mode includes the runtime and manager implementation in the IPK.
USB-first mode keeps only the bootstrap stub, registration assets and cleanup helper internally; it emits
`atl-manager32.tar.gz` and `atl-runtime32.tar.gz`, each with a checksum. Copy both archives and both checksum files
intact to `webosatl/` on USB before installing the bootstrap. The first launch extracts the manager/Python bundle;
the Storage page installs the runtime bundle. Some wrapper registrations and mutable app data still use internal
storage.

## Tests

- `build/tests/page/`: the manager page in Chromium (Playwright) against a mock server: `upload.js` (file picker
  takes .apk/.apks/.xapk/.apkm, refuses other files; no WebView row), `t.js` (Copy summary, also over plain http).
  `npm i playwright@1 && npx playwright install chromium`, then `python3 mock.py ../../manager/nrmgr.py & node upload.js`.
- `build/tests/test_report.py`: problem reports and the QR code (`python3 build/tests/test_report.py`).
- `build/tools/test_logtrim.sh`: the log trim of `run.sh` (run with busybox sh).

## Installing on a TV

Install the IPK with Dev Manager or `luna-send-pub -i luna://com.webos.appInstallService/dev/install
'{"id":"io.github.sarahahzub.webosatl","ipkUrl":"<path>","subscribe":true}'`. Keep the IPK on `/home` or a
download folder, not in the TV's small `/tmp`. webOS's installer needs the installed size minus the size already
installed. After a manager update, use Reinstall on each app's card so it gets the new launcher.

Package IDs: the manager `io.github.sarahahzub.webosatl`, its marker service `io.github.sarahahzub.webosatl.service`,
the uninstall-cleanup helper `io.github.sarahahzub.webosatl.clean` and the apps `io.github.sarahahzub.webosatl.app.*`.

## Optional Root Edition

On a rooted TV with Homebrew Channel installed, open the manager's Root Edition panel and explicitly enable the
supervisor. The manager calls Homebrew Channel's root execution service with a fixed, allow-listed helper action;
Android app processes themselves continue to run under their normal app identity. The helper is copied into a root-owned
`/var/lib/webosbrew/atl-webos-enhanced/` directory and invoked by a regular executable boot hook under
`/var/lib/webosbrew/init.d/` (Homebrew Channel runs that directory with `run-parts`). Its PID, bounded diagnostic log
and the Android apps-root path are stored beside the helper. The boot hook does not execute code from the manager app directory.

The supervisor checks ATL app processes every five seconds and applies only Linux nice priorities to their threads:
Boost `-2`, Balanced `-1`, System `0`, Eco `+3`, and hidden Keep-alive apps `+6`. It verifies the app's `/proc` command line
against that app's exact `app.apk` path before touching a process. It does not change CPU clocks, governors, CPU
affinity, scheduler class, OOM scores, cgroups, mounts, firmware, signed images or system partitions. Disable removes
the startup hook and stops the supervisor; Remove also deletes its own state directory. Existing apps are not
modified when Root Edition is removed.

The Root Edition is optional and does not make the Android runtime privileged. Keep alive means the launcher does
not ask xdgshim to close the app on Home; it is not Android Activity pause/resume or true process suspension. A hidden
app continues to occupy memory and may keep playing audio or using the network. Use it selectively on memory-limited
TVs. A per-app profile takes effect on the next app start; the supervisor applies its CPU priority during the next
five-second scan.

## Runtime limits

The manager must remain open while installing (webOS stops developer apps that are not in front). The Root Edition
does not close LG's preloaded apps or reclaim their memory. The runtime is unpacked rather than mounted from a
SquashFS image. Root CPU priority tuning can improve scheduling responsiveness under contention, but it cannot make
a slow CPU or unsupported GPU faster. ART startup timing reports runtime stages; it is not a substitute for
on-device frame-time or decoder benchmarks.
