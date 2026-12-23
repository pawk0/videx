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

# micromamba installs the package and its libraries: one static binary, taken from conda-forge's
# own micromamba package, which conda-forge never replaces once published. (The same binary is
# also attached to the mamba-org/micromamba-releases GitHub release, but that release's assets can
# be re-uploaded: in December 2026 its linux-64 one was swapped for a binary that differs from
# conda-forge's build, and the pin below stopped matching.) Two checks: the package against its
# sha256 in conda-forge's repodata.json, and the binary inside against the sum the release's
# .sha256 file gave before the swap.
# Raise the version and all four sums together.
micromamba_version=2.10.0
micromamba_build=0
case $(uname -s) in
  Linux)
    platform=linux-64 member=bin/micromamba
    package_sha256=9a97976244929bbae28fb1fae504e74a3e7e6d1932870e3a03321f01b7fbd07b
    sha256=701f39c06f8e6a670a0e186c8479b9e5c0502a2f0cda6cef65d83bdd2875e8bd ;;
  MINGW* | MSYS* | CYGWIN*)
    platform=win-64 member=Library/bin/micromamba.exe
    package_sha256=6283f25f8142606d86e81a43c7103b5d4f1d5c2027e3f9d7326eff23b33930d8
    sha256=f8b4284bd4eb1134122eaf93b3ea6c7be567e596de5829e1a6f478e34e41974a ;;
  *) echo "no FFmpeg install for $(uname -s); see .github/ffmpeg/install.sh" >&2; exit 1 ;;
esac

# On Windows, paths as D:/a/b, which both bash and micromamba.exe read (CI passes D:\a\b).
[ "$platform" = win-64 ] && prefix=$(cygpath --mixed "$prefix")
# Next to PREFIX, not in the system's temporary folder: micromamba hard-links files from its
# package cache into PREFIX, and has to copy them when the two are on different drives.
mkdir -p "$(dirname "$prefix")"
work=$(mktemp -d "$(dirname "$prefix")/ffmpeg-install.XXXXXX")
trap 'rm -rf "$work"' EXIT
package=micromamba-$micromamba_version-$micromamba_build.tar.bz2
curl -fsSL --retry 3 -o "$work/$package" "https://conda.anaconda.org/conda-forge/$platform/$package"
echo "$package_sha256  $work/$package" | sha256sum --check --quiet
# From inside the work folder: GNU tar (Git Bash) reads D:/a/b as a remote host D and path a/b.
(cd "$work" && tar -xjf "$package" "$member")
micromamba=$work/$member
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
