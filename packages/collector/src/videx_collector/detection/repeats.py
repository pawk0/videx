"""The ``repeated_video`` read check: a piece of the video stored twice in a row, as a downloader
leaves when it writes a segment twice, or writes part of one, fails, and then writes it whole.

The packet scan (``videx_collector.inspection``) gives each packet of the primary video stream
with a hash of its payload (``ffprobe -show_data_hash murmur3``, ``packet=data_hash``), so the
check works in any container: a remux gives the copy timestamps of its own, but keeps the bytes.
Audio is left out, since silence and steady tones encode to the same packets again and again.

A copy is a run of packets with the same hashes as the packets a fixed distance before them. It
counts when:

- it reaches back over the whole distance, less ``REPEAT_SLACK`` packets: the copies are then
  back to back, unlike an advert shown again later. The slack is for a first copy that was cut
  off, whose last packet is damaged;
- it is at least ``REPEAT_MIN_PACKETS`` long and holds a keyframe, as every segment does;
- it cannot be a picture standing still. Some encoders turn a black screen or a title card into
  the same few packets for every keyframe interval, but those have few sizes between them, where
  moving pictures give nearly every packet its own. So at least ``REPEAT_MIN_PACKETS`` of its
  packets, and one in ``REPEAT_SIZE_SHARE``, must differ in size, unless the packets also repeat
  the timestamps, as in joined MPEG-TS segments: an encoder never does that.

Details: ``repeats`` (how many), ``first_at_us`` (where the piece first repeated starts, measured
like the timestamp gaps), ``longest_us`` (how much video the longest repeats).
"""

from array import array
from collections.abc import Iterator
from dataclasses import dataclass

from videx_contracts.detections import DetectionInput

REPEAT_MIN_PACKETS = 10
REPEAT_SLACK = 2
REPEAT_SIZE_SHARE = 4


@dataclass(frozen=True, slots=True)
class Repeats:
    """What the packet scan found of video stored twice in a row."""

    repeats: int = 0
    first_at_us: int = 0
    longest_us: int = 0

    def detection(self) -> DetectionInput | None:
        if not self.repeats:
            return None
        return DetectionInput(
            code="repeated_video",
            details={
                "repeats": self.repeats,
                "first_at_us": self.first_at_us,
                "longest_us": self.longest_us,
            },
        )


class RepeatScan:
    """Collects the packets of one video stream, in file order, and finds the pieces stored twice
    in a row."""

    def __init__(self) -> None:
        self._payloads = array("Q")  # The first 64 bits of each payload's hash.
        self._sizes = array("Q")
        self._times: list[int | None] = []
        self._keyframes: list[int] = []

    def feed(self, payload_hash: str, size: int, at_us: int | None, keyframe: bool) -> None:
        """One packet; ``payload_hash`` as ffprobe prints it (``murmur3:HEX``), and nothing is
        kept of a packet without one."""
        digest = payload_hash.rpartition(":")[2]
        if not digest:
            return
        if keyframe:
            self._keyframes.append(len(self._payloads))
        self._payloads.append(int(digest[:16], 16))
        self._sizes.append(size)
        self._times.append(at_us)

    def result(self, origin_us: int | None) -> Repeats:
        """What was found; positions count from ``origin_us``."""
        starts: list[int] = []
        longest = 0
        for start, length, distance in self._runs():
            count = min(length, distance)  # A run can go on into a third copy.
            if not self._is_copy(start, count, distance):
                continue
            first = start - distance
            times = [t for t in self._times[first : first + count] if t is not None]
            if times:
                starts.append(min(times))
                span = max(times) - min(times)
                longest = max(longest, span + span // max(1, len(times) - 1))
        if not starts:
            return Repeats()
        return Repeats(len(starts), max(0, min(starts) - (origin_us or 0)), longest)

    def _runs(self) -> Iterator[tuple[int, int, int]]:
        """Each longest run of packets that equal those ``distance`` before them, as (start,
        length, distance), when it covers that distance. Runs are looked for at the keyframes,
        each compared with the last one like it."""
        payloads = self._payloads
        seen: dict[int, int] = {}
        ends: dict[int, int] = {}  # Where the last run at each distance ended.
        for index in self._keyframes:
            before = seen.get(payloads[index])
            seen[payloads[index]] = index
            if before is None:
                continue
            distance = index - before
            if index < ends.get(distance, 0):
                continue
            start = index
            while start > distance and payloads[start - 1] == payloads[start - 1 - distance]:
                start -= 1
            end = index + 1
            while end < len(payloads) and payloads[end] == payloads[end - distance]:
                end += 1
            ends[distance] = end
            if end - start >= distance - REPEAT_SLACK:
                yield start, end - start, distance

    def _is_copy(self, start: int, count: int, distance: int) -> bool:
        """Whether ``count`` packets from ``start`` on, equal to those ``distance`` before, were
        copied rather than encoded alike (see the module docstring)."""
        if count < REPEAT_MIN_PACKETS:
            return False
        times = self._times[start : start + count]
        if None not in times and times == self._times[start - distance : start - distance + count]:
            return True
        sizes = len(set(self._sizes[start : start + count]))
        return sizes >= max(REPEAT_MIN_PACKETS, count / REPEAT_SIZE_SHARE)
