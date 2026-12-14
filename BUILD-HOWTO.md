# Building ATL WebOS 0.5.0 (USB-first)

The default build mode is **USB-first**. It creates a small internal webOS bootstrap IPK plus two external bundles:

- `io.github.sarahahzub.webosatl_0.5.0_arm.ipk`: a minimal webOS registration/launch stub. webOS Developer Mode installs this small package in its normal internal app location.
- `atl-manager32.tar.gz` and its `.sha256` file: the bundled Python interpreter, manager server/UI, GTK/Wayland window helper and native manager-side helpers. The bootstrap verifies and extracts this to USB automatically on first launch.
- `atl-runtime32.tar.gz` and its `.sha256` file: the ARM32 ATL/ART runtime, FFmpeg libraries, ART boot image and runtime support files.

The Developer Mode install service used by ATL accepts an IPK URL and package ID but does not expose an install destination. Therefore the manager cannot honestly promise a fully external webOS package install. USB-first moves the manager implementation, large runtime, and new APK payloads to external storage before app installation. A small amount of internal storage is still required for the webOS registration stub, each Android app's small launcher wrapper, native libraries that the jailer requires locally, and temporary preparation data.

## Build it

1. Fork the complete source tree to a GitHub repository where you have write access. Keep `runtime-build/`, `native/`, `manager/` and `.github/workflows/` intact.
2. Push this source tree to the fork's `main` branch and enable Actions.
3. Open **Actions → Build ATL WebOS → Run workflow**, select `main`, enter version `0.5.0`, and choose `USB-first` for package mode. Leave the runtime override blank to build a fresh runtime from this source. The workflow runs on the required ARM runner, compiles the ARM32 runtime/ART boot image, builds the manager bootstrap and runs the tests.
4. Download the IPK and all four bundle/checksum files from the completed run's `atl-webos-0.5.0` artifact, or from its prerelease. Do not treat a failed or incomplete workflow as a release.

## Prepare the USB drive

1. Use a reliable USB 3 SSD or fast flash drive with at least 2 GB free (more is better). NTFS is recommended; FAT32 is supported if each archive is under its 4 GB per-file limit. webOS support for formats and executable mount flags can vary by TV/firmware. Do not use an ext4-only stick for this workflow.
2. On a PC, create a folder named `webosatl` on the USB drive.
3. Copy **all four files** into that folder: `atl-manager32.tar.gz`, `atl-manager32.tar.gz.sha256`, `atl-runtime32.tar.gz` and `atl-runtime32.tar.gz.sha256`. Do not extract either archive on the PC. Keep the filenames unchanged.
4. Connect the drive to the TV after webOS has started.
5. Install only the small manager bootstrap IPK using Developer Mode / Dev Manager. Launch ATL WebOS. The bootstrap validates and unpacks the manager/Python bundle to USB, then displays the local manager URL and PIN. It does not try to start ART from internal flash.
6. On a phone or PC connected to the same home network, open that URL and enter the PIN. Open the **Storage** card. Select the detected USB drive and tap **Install ATL runtime here**. ATL checks the runtime checksum and archive contents, tests ARM executable loading from that mount, extracts to staging, then switches to the USB runtime. With the rooted Homebrew Channel service available, it may try a narrowly scoped `exec` remount for that one USB mount if necessary.
7. Keep the USB drive connected. After runtime activation, upload APKs or paste their download URLs in the manager page. New APK payloads are staged on USB before the small per-app webOS launcher wrapper is installed. ART caches are moved to USB where the signed jail configuration and filesystem permit it.

## Make apps feel as responsive as possible

- For Android TV/Leanback apps, select the **TV** profile. For phone-style apps controlled with the Magic Remote pointer, select **Phone**. Both profiles select Skia GPU drawing, hardware video decoding and the LG A/V pipeline; Compatibility is a fallback for apps that misrender or fail with the newer paths.
- ATL prepares the app's DEX at install and uses `assets/dexopt/baseline.prof` when the APK includes it, compiling hot startup methods ahead of the first launch. This is already part of the supplied runtime/manager design.
- Use a fast USB 3 SSD for the manager/runtime, and keep enough free internal storage for webOS registration, each app's small wrapper and any native/cache files the TV jail cannot relocate.
- These settings improve the available ATL execution paths; they do not make Android framework calls identical to native webOS calls. Real input latency, cold/warm launch and frame pacing must be checked on the TV.

## What USB-first does not do

- It does not relocate webOS's own manager installation/registration to USB.
- It does not guarantee that every TV USB mount permits execution. If the `exec` probe fails, ATL refuses activation instead of leaving a half-working runtime.
- It does not move webOS's app registration or every app-private mutable state to USB. Keep internal free space for the tiny manager bootstrap, per-app launcher wrappers, some extracted native libraries and any caches the jail cannot relocate.
- It does not make Android APIs identical to native Android, bypass DRM/Play Integrity or support 64-bit-only APKs on this ARM32 runtime.
- A USB flash drive can be slower than internal storage for random reads/writes. USB-first solves the internal-space problem; it is not automatically faster. Prefer a fast USB 3 SSD, and compare cold/warm startup on the actual TV.

## Safety and recovery

- Back up the existing working ATL manager and app data before testing.
- Keep the USB connected during installs, upgrades and app launches. Removing it while apps are running will cause failures.
- Runtime activation validates before switching and keeps a previous runtime until the new runtime is proven executable. If the drive is removed later, reconnect it before starting ATL.
- To return to an internal runtime, rebuild/install the `internal` package mode or restore a backed-up manager/runtime. Do not manually delete a runtime tree while `rt/` is linked to it.
