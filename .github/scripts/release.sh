#!/bin/bash
# release.sh VERSION SHA IPK_DIR SRC_DIR [RUNTIME_ASSET] [PACKAGE_MODE]: attaches a finished build to the pre-release v<VERSION>
# (build.yml, job Pre-release). A pre-release is never "latest", so neither Homebrew Channel nor this repository's
# webosbrew/apps.json offer it as an update: publish.yml does that after testing.
#   notes:    the "## <VERSION>" section of SRC_DIR/CHANGES.md (none = no notes), plus the runtime image it was built on
#   manifest: the app's entry in SRC_DIR/webosbrew/apps.json with this version, IPK URL, sha256 and size
# A pre-release of the same version is replaced (a rebuild); a published release is never touched.
# NOTES_ONLY=1 prints the notes and the manifest without touching GitHub (for testing).
set -euo pipefail
VER=$1 SHA=$2 IPK_DIR=$3 SRC=$4 RUNTIME=${5:-} MODE=${6:-internal}
REPO=${GITHUB_REPOSITORY:-sarahahzub/WebOS-ATL}
TAG=v$VER ID=io.github.sarahahzub.webosatl TITLE="ATL WebOS"
IPK=$IPK_DIR/${ID}_${VER}_arm.ipk
[ -f "$IPK" ] || { echo "no $IPK"; ls -la "$IPK_DIR"; exit 1; }
OUT=$(mktemp -d)

python3 - "$SRC/CHANGES.md" "$VER" "$TITLE" "$RUNTIME" "$REPO" "$MODE" > "$OUT/notes.md" <<'EOF'
import re, sys
changes, ver, title, runtime, repo = sys.argv[1:6]
body, inside = [], False
try:
    lines = open(changes, encoding="utf-8").read().splitlines()
except OSError:
    lines = []
for l in lines:
    if re.match(r"^## ", l):
        if inside:
            break
        inside = re.match(r"^## v?%s\b" % re.escape(ver), l) is not None
        continue
    if inside:
        body.append(l)
text = "\n".join(body).strip()
print("## %s %s\n" % (title, ver))
if text:
    print(text + "\n")
print("Install: Developer Mode, then this IPK with webOS Dev Manager or `ares-install`, or add this Homebrew Channel "
      "repository: `https://raw.githubusercontent.com/%s/main/webosbrew/apps.json`." % repo)
if runtime:
    print("\nBuilt on the runtime image `%s` (release `builds-2`)." % runtime)
if len(sys.argv) > 6 and sys.argv[6] == "usb-first":
    print("\n**USB-first installation:** the small bootstrap IPK still registers internally with webOS. Copy `atl-manager32.tar.gz` + its SHA-256 file and `atl-runtime32.tar.gz` + its SHA-256 file into `webosatl/` on a writable USB drive. The manager code and bundled Python unpack to USB automatically on first launch; then install the ART runtime from the Storage card before adding Android apps.")
EOF

python3 - "$SRC/webosbrew/apps.json" "$ID" "$TITLE" "$VER" "$IPK" "$REPO" "$TAG" > "$OUT/$ID.manifest.json" <<'EOF'
import hashlib, json, os, sys
apps, pid, title, ver, ipk, repo, tag = sys.argv[1:8]
base = {}
try:
    base = next(p["manifest"] for p in json.load(open(apps))["packages"] if p["id"] == pid)
except (OSError, StopIteration, KeyError, ValueError):
    pass
m = dict(base) or {"id": pid, "type": "native", "title": title, "rootRequired": False,
                   "sourceUrl": "https://github.com/" + repo}
m.update(id=pid, version=ver,
         ipkUrl="https://github.com/%s/releases/download/%s/%s" % (repo, tag, os.path.basename(ipk)),
         ipkHash={"sha256": hashlib.sha256(open(ipk, "rb").read()).hexdigest()},
         ipkSize=os.path.getsize(ipk))
print(json.dumps(m, indent=2))
EOF

if [ "${NOTES_ONLY:-0}" = 1 ]; then
	echo "== notes"; cat "$OUT/notes.md"; echo "== manifest"; cat "$OUT/$ID.manifest.json"; exit 0
fi

ASSETS=("$IPK" "$OUT/$ID.manifest.json")
if [ "$MODE" = usb-first ]; then
  BUNDLE=$IPK_DIR/atl-runtime32.tar.gz
  CHECKSUM=$BUNDLE.sha256
  [ -s "$BUNDLE" ] && [ -s "$CHECKSUM" ] || { echo "USB-first release is missing the runtime bundle/checksum"; exit 1; }
  (cd "$IPK_DIR" && sha256sum -c "$(basename "$CHECKSUM")")
  ASSETS+=("$BUNDLE" "$CHECKSUM")
  MANAGER_BUNDLE=$IPK_DIR/atl-manager32.tar.gz
  MANAGER_CHECKSUM=$MANAGER_BUNDLE.sha256
  [ -s "$MANAGER_BUNDLE" ] && [ -s "$MANAGER_CHECKSUM" ] || { echo "USB-first release is missing the manager bundle/checksum"; exit 1; }
  (cd "$IPK_DIR" && sha256sum -c "$(basename "$MANAGER_CHECKSUM")")
  ASSETS+=("$MANAGER_BUNDLE" "$MANAGER_CHECKSUM")
fi

pre=$(gh api "repos/$REPO/releases/tags/$TAG" --jq '.prerelease' 2>/dev/null || echo none)
case "$pre" in
false) echo "::error::$TAG is already a published release: not changed"; exit 1 ;;
true)  echo "replacing the pre-release $TAG (rebuild)"; gh release delete "$TAG" -R "$REPO" --cleanup-tag -y ;;
esac
gh release create "$TAG" -R "$REPO" --target "$SHA" --title "$TITLE $VER" --notes-file "$OUT/notes.md" \
	--prerelease --latest=false "${ASSETS[@]}"
url=$(gh release view "$TAG" -R "$REPO" --json url --jq .url)
echo "pre-release: $url"
if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
	{
		echo "## Pre-release"
		echo
		echo "[$TAG]($url) with the IPK, manifest and the runtime/manager USB bundles when selected. Not offered as an update yet: after testing, run **Actions → Publish update** with version $VER."
	} >> "$GITHUB_STEP_SUMMARY"
fi
exit 0
