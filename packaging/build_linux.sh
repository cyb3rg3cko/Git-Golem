#!/usr/bin/env bash
# Builds the Linux binary and a .deb package into dist/.
#
#   bash packaging/build_linux.sh
#
# Optional environment variables:
#   VERSION     e.g. 1.2.0 or v1.2.0 (default: latest git tag, else 0.1.0)
#   PYTHON      Python to build with (default: python3) — must have Tkinter
#   MAINTAINER  "Name <email>" for the .deb (default: from GitHub or your git config)
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
ROOT="$PWD"

APP=git-project-manager
PYTHON="${PYTHON:-python3}"
VERSION="${VERSION:-$(git describe --tags --abbrev=0 2>/dev/null || echo 0.1.0)}"
VERSION="${VERSION#v}"
DEB_VERSION="${VERSION//-/\~}"          # 1.0.0-beta -> 1.0.0~beta (sorts before 1.0.0)
ARCH="$(dpkg --print-architecture 2>/dev/null || echo amd64)"

# GitHub owner/repo, used for the AppStream app ID and homepage (CI sets GITHUB_REPOSITORY).
REPO_SLUG="${GITHUB_REPOSITORY:-$( { git remote get-url origin 2>/dev/null || true; } \
    | sed -nE 's#.*github\.com[:/]+([^/]+/[^/]+)$#\1#p' | sed 's/\.git$//')}"
OWNER="${REPO_SLUG%%/*}"
OWNER_ID="$(printf '%s' "${OWNER:-local}" | tr 'A-Z' 'a-z' | tr -c 'a-z0-9_\n' '_')"
case "$OWNER_ID" in [0-9]*) OWNER_ID="_$OWNER_ID" ;; esac   # an ID part can't start with a digit
APPID="${APPID:-io.github.${OWNER_ID}.git_project_manager}"  # reverse-DNS ID that software centers use
HOMEPAGE="${REPO_SLUG:+https://github.com/$REPO_SLUG}"

if [ -z "${MAINTAINER:-}" ]; then
    if [ -n "${GITHUB_REPOSITORY_OWNER:-}" ]; then
        MAINTAINER="$GITHUB_REPOSITORY_OWNER <$GITHUB_REPOSITORY_OWNER@users.noreply.github.com>"
    else
        MAINTAINER="$(git config user.name || echo Unknown) <$(git config user.email || echo unknown@localhost)>"
    fi
fi

[ -f icon.png ] || { echo "icon.png is missing from the project folder." >&2; exit 1; }
"$PYTHON" -c 'import tkinter' 2>/dev/null || {
    echo "$PYTHON has no Tkinter. Install it (e.g. sudo apt install python3-tk) or set PYTHON=..." >&2; exit 1; }

echo "==> Building $APP $VERSION ($ARCH)"
rm -rf build dist
"$PYTHON" -m venv build/venv
VPY="$ROOT/build/venv/bin/python"
"$VPY" -m pip install --quiet --upgrade pip pyinstaller pillow
"$VPY" packaging/make_icons.py

echo "==> PyInstaller"
"$VPY" -m PyInstaller --noconfirm --clean --onefile --windowed \
    --name "$APP" \
    --add-data "$ROOT/icon.png:." \
    --workpath build/pyinstaller --specpath build --distpath dist \
    git_project_manager.py

echo "==> .deb"
PKG="build/deb/${APP}_${DEB_VERSION}_${ARCH}"
mkdir -p "$PKG/DEBIAN" "$PKG/usr/bin" "$PKG/usr/share/applications" "$PKG/usr/share/metainfo" \
         "$PKG/usr/share/icons/hicolor/256x256/apps" "$PKG/usr/share/pixmaps"
install -m 755 "dist/$APP" "$PKG/usr/bin/$APP"
install -m 644 build/icon-256.png "$PKG/usr/share/icons/hicolor/256x256/apps/$APP.png"
install -m 644 build/icon-256.png "$PKG/usr/share/pixmaps/$APP.png"

# The menu entry is named after the AppStream ID so software centers can link the two.
cat > "$PKG/usr/share/applications/$APPID.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Git Project Manager
Comment=Maintain your GitHub projects
Exec=$APP
Icon=$APP
Terminal=false
Categories=Development;RevisionControl;
StartupWMClass=Git-project-manager
EOF

# AppStream metadata: without it, Discover / GNOME Software don't list the app as installed
# and offer no Remove button. <pkgname> ties it to this .deb so they can uninstall it.
URL_LINES=""
if [ -n "$HOMEPAGE" ]; then
    URL_LINES="  <url type=\"homepage\">$HOMEPAGE</url>
  <url type=\"bugtracker\">$HOMEPAGE/issues</url>
"
fi
cat > "$PKG/usr/share/metainfo/$APPID.metainfo.xml" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<component type="desktop-application">
  <id>$APPID</id>
  <metadata_license>CC0-1.0</metadata_license>
  <name>Git Project Manager</name>
  <summary>Maintain your GitHub projects</summary>
  <description>
    <p>Import, create and clone projects, run git commands from buttons, log in to GitHub once,
    create releases, download build files, and keep a log of every command.</p>
  </description>
  <developer id="com.github.${OWNER_ID}">
    <name>${OWNER:-Git Project Manager}</name>
  </developer>
  <launchable type="desktop-id">$APPID.desktop</launchable>
  <pkgname>$APP</pkgname>
  <icon type="stock">$APP</icon>
  <categories>
    <category>Development</category>
    <category>RevisionControl</category>
  </categories>
  <provides>
    <binary>$APP</binary>
  </provides>
${URL_LINES}  <content_rating type="oars-1.1"/>
  <releases>
    <release version="$VERSION" date="$(date -u +%Y-%m-%d)"/>
  </releases>
</component>
EOF

# Refresh the software-center catalogue and menus after install and removal,
# so Discover shows (or drops) the app without waiting for its next scheduled refresh.
for script in postinst postrm; do
    cat > "$PKG/DEBIAN/$script" <<'EOF'
#!/bin/sh
set -e
if command -v appstreamcli >/dev/null 2>&1; then appstreamcli refresh-cache --force >/dev/null 2>&1 || true; fi
if command -v update-desktop-database >/dev/null 2>&1; then update-desktop-database -q /usr/share/applications || true; fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then gtk-update-icon-cache -q -t -f /usr/share/icons/hicolor || true; fi
exit 0
EOF
    chmod 755 "$PKG/DEBIAN/$script"
done

cat > "$PKG/DEBIAN/control" <<EOF
Package: $APP
Version: $DEB_VERSION
Section: devel
Priority: optional
Architecture: $ARCH
Depends: git
Maintainer: $MAINTAINER
Installed-Size: $(du -sk "$PKG/usr" | cut -f1)
Description: Desktop app for maintaining GitHub projects
 Import, create and clone projects, run git commands from buttons,
 log in to GitHub once, create releases, and keep a log of every command.
EOF

dpkg-deb --build --root-owner-group "$PKG" "dist/${APP}_${DEB_VERSION}_${ARCH}.deb"
mv "dist/$APP" "dist/${APP}-${VERSION}-linux-${ARCH}"

echo "==> Done:"
ls -lh dist
