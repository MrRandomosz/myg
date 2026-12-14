# ATL WebOS 0.5.0: USB-first bootstrap and Root Performance Edition

This source tree packages ATL for storage-constrained LG webOS TVs. USB-first keeps the full manager/Python implementation, the ARM32 ART runtime, and newly uploaded APK payloads on a connected USB drive. webOS still installs a very small bootstrap and registers each app's launcher wrapper internally; that is a platform limitation, not something a repacked IPK can safely bypass.

## USB-first files

The workflow creates:

- `io.github.sarahahzub.webosatl_0.5.0_arm.ipk`: minimal internal webOS registration/launch bootstrap.
- `atl-manager32.tar.gz` and checksum: Python, manager page, native manager UI/Wayland helpers, support modules and license notices.
- `atl-runtime32.tar.gz` and checksum: ART/ATL runtime and compiled boot image.

Copy both archives and both checksum files to `webosatl/` on a USB drive before installing the small IPK. The bootstrap extracts the manager bundle on first launch. The manager Storage page then installs the runtime from the USB bundle. New APK payloads are stored externally after the runtime is active.

## Performance work already present in the source

- App installation prepares DEX and compiles methods from an APK baseline profile when it exists.
- TV and Phone profiles choose Skia GPU drawing, hardware video decoding and the LG A/V pipeline; Compatibility is available for problem apps.
- System and per-app telemetry covers CPU, RAM, swap, memory PSI, ATL, xdgshim, atlvdec and frame-pacing counters when available.
- Root Edition provides conservative nice-priority profiles and opt-in hidden-app memory reclaim, without CPU overclocking or modifying system partitions.

This remains Android Translation Layer, not a full Android OS. ART executes the ARM32 app bytecode while Android APIs are mapped to GTK/Wayland and LG services. This build does not claim zero lag or a measured speed increase. USB storage can be slower than internal eMMC; a fast USB 3 SSD is preferred.

## Build status

The source, bootstrap packaging logic and automated tests are prepared. This environment did not execute the ARM-native `Build ATL WebOS` workflow, so no 0.5.0 IPK or runtime archives are included. Use `BUILD-HOWTO.md` in a writable GitHub fork to run the actual ARM32 build, then test the prerelease on the TV before installing it as a daily driver.
