#!/usr/bin/env bash
# Install an FFmpeg the tests run on into PREFIX, from conda-forge, on Linux or Windows (Git Bash).
#   .github/ffmpeg/install.sh newest|oldest|latest PREFIX
# newest and oldest are the versions pinned in .github/ffmpeg/versions; latest is conda-forge's
# newest release, for the scheduled workflow that looks for new ones. Prints the bin folder
# holding ffmpeg and ffprobe; on GitHub Actions, also adds it to PATH for the following steps
# and sets the step output "version".
#
# conda-forge keeps every release for every platform, so a pin keeps working, and both OSes get
# FFmpeg built from the same recipe. Its GPL builds include libx264, which the tests encode with.
set -euo pipefail

which=${1:?usage: install.sh newest|oldest|latest PREFIX}
prefix=${2:?usage: install.sh newest|oldest|latest PREFIX}
here=$(cd "$(dirname "$0")" && pwd)

case $which in
  newest | oldest)
    version=$(sed -n "s/^$which=//p" "$here/versions")
    [ -n "$version" ] || { echo "no $which= line in $here/versions" >&2; exit 1; }
    spec="ffmpeg=$version=gpl*"
    ;;
  latest) spec="ffmpeg=*=gpl*" ;;
  *) echo "unknown release '$which'; use newest, oldest or latest" >&2; exit 2 ;;
esac

# micromamba installs the package and its libraries; one static binary, checked against these
# sums (from the release's .sha256 files). Raise the version and both sums together.
micromamba_version=2.10.0-0
case $(uname -s) in
  Linux) platform=linux-64 sha256=701f39c06f8e6a670a0e186c8479b9e5c0502a2f0cda6cef65d83bdd2875e8bd ;;
  MINGW* | MSYS* | CYGWIN*)
    platform=win-64 sha256=f8b4284bd4eb1134122eaf93b3ea6c7be567e596de5829e1a6f478e34e41974a ;;
  *) echo "no FFmpeg install for $(uname -s); see .github/ffmpeg/install.sh" >&2; exit 1 ;;
esac

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
# On Windows, paths as D:/a/b, which both bash and micromamba.exe read (CI passes D:\a\b).
if [ "$platform" = win-64 ]; then
  prefix=$(cygpath --mixed "$prefix")
  work=$(cygpath --mixed "$work")
fi
micromamba=$work/micromamba
[ "$platform" = win-64 ] && micromamba=$micromamba.exe
release=https://github.com/mamba-org/micromamba-releases/releases/download/$micromamba_version
curl -fsSL --retry 3 -o "$micromamba" "$release/micromamba-$platform"
echo "$sha256  $micromamba" | sha256sum --check --quiet
chmod +x "$micromamba"

# A package cache of its own, removed with the work folder: nothing outside PREFIX is kept.
MAMBA_ROOT_PREFIX=$work/root "$micromamba" create --yes --quiet --prefix "$prefix" \
  --override-channels --channel conda-forge "$spec" >&2

bin=$prefix/bin
[ "$platform" = win-64 ] && bin=$prefix/Library/bin
"$bin/ffprobe" -version | sed -n 1p >&2
# The package's record is conda-meta/ffmpeg-VERSION-BUILD.json.
record=$(cd "$prefix/conda-meta" && echo ffmpeg-[0-9]*.json)
installed=${record#ffmpeg-}
installed=${installed%%-*}

if [ -n "${GITHUB_ACTIONS:-}" ]; then
  if [ "$platform" = win-64 ]; then cygpath --windows "$bin" >> "$GITHUB_PATH"; else echo "$bin" >> "$GITHUB_PATH"; fi
  echo "version=$installed" >> "$GITHUB_OUTPUT"
fi
echo "$bin"
