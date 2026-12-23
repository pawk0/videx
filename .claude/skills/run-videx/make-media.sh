#!/usr/bin/env bash
# Build small test videos for collection, each 12 s with audio, in DIR:
#   Clean.mkv             nothing to detect
#   HLS.gap.ts            raw HLS segments joined with segment 2 missing:
#                         timestamp_gaps + continuity_breaks
#   HLS.repeat.mp4        the segments with segment 2 joined twice, then remuxed:
#                         repeated_video
#   DASH.gap.mp4          raw fragmented MP4 with fragment 2 missing:
#                         timestamp_gaps + missing_fragments
#   DASH.untimed-gap.mp4  the same without tfdt boxes: missing_fragments only
#   Silent.mp4            no audio track: audio_missing
# Modification times are set an hour back, so the collector's hash cache trusts them.
#   .claude/skills/run-videx/make-media.sh DIR
set -euo pipefail
out=${1:?usage: make-media.sh DIR}
mkdir -p "$out"
src=$(mktemp -d)
trap 'rm -rf "$src"' EXIT
ff() { ffmpeg -nostdin -v error -y "$@"; }
video=(-f lavfi -i testsrc=duration=12:size=320x240:rate=10)
audio=(-f lavfi -i sine=duration=12)

ff "${video[@]}" "${audio[@]}" -c:v libx264 -c:a aac -shortest "$out/Clean.mkv"
ff "${video[@]}" -c:v libx264 "$out/Silent.mp4"

mkdir "$src/hls"
(cd "$src/hls" && ff "${video[@]}" "${audio[@]}" -c:v libx264 -g 20 -c:a aac -shortest \
  -hls_time 2 -hls_list_size 0 -hls_segment_filename seg%d.ts index.m3u8)
cat "$src"/hls/seg{0,1,3,4,5}.ts > "$out/HLS.gap.ts"
cat "$src"/hls/seg{0,1,2,2,3,4,5}.ts > "$src/repeat.ts"
ff -i "$src/repeat.ts" -map 0 -c copy -bsf:a aac_adtstoasc "$out/HLS.repeat.mp4"

ff "${video[@]}" "${audio[@]}" -c:v libx264 -g 20 -keyint_min 20 -sc_threshold 0 -c:a aac \
  -shortest -movflags +dash -frag_duration 2000000 "$src/dash.mp4"
python3 - "$src/dash.mp4" "$out" <<'EOF'
import sys
from pathlib import Path

data, out = Path(sys.argv[1]).read_bytes(), Path(sys.argv[2])
kept, index, pos = bytearray(), -1, 0
while pos < len(data):  # Top-level boxes; drop the moof and mdat of fragment 2.
    size, kind = int.from_bytes(data[pos : pos + 4], "big"), data[pos + 4 : pos + 8]
    index += kind == b"moof"
    if not (index == 2 and kind in (b"moof", b"mdat")):
        kept += data[pos : pos + size]
    pos += size
(out / "DASH.gap.mp4").write_bytes(kept)
# Same size: players skip a "free" box, so the fragments lose their start times.
(out / "DASH.untimed-gap.mp4").write_bytes(bytes(kept).replace(b"tfdt", b"free"))
EOF

touch -d "1 hour ago" "$out"/*
ls -l "$out"
