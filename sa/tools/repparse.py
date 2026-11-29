"""GTA SA v1.0 US replay.rep parser / validator.

File layout (SaveReplayToHD 0x45C340 / PlayReplayFromHD 0x460390):
  8-byte header "GtaSA29\\0", then N x 100000-byte buffers, oldest first,
  the last one is the "current" slot. Inside a buffer: packet stream, 0 = end.
Packet sizes: CReplay::FindSizeOfPacket 0x45C850.
"""
import os
import struct
import sys
from collections import Counter

BUFSZ = 100000
HEADER = b"GtaSA29\x00"
SIZES = {1: 52, 2: 56, 3: 8, 4: 52, 5: 88, 6: 4, 7: 8, 8: 4, 9: 8, 10: 28,
         11: 20, 12: 16, 13: 4, 14: 4, 15: 56, 16: 56, 17: 60, 18: 76, 19: 120}
NAMES = {0: "END", 1: "VEHICLE", 2: "BIKE", 3: "PED_HEADER", 4: "PED_UPDATE",
         5: "GENERAL", 6: "CLOCK", 7: "WEATHER", 8: "ENDOFFRAME", 9: "TIMER",
         10: "BULLET_TRACES", 11: "PARTICLE", 12: "MISC", 13: "DELETED_VEH",
         14: "DELETED_PED", 15: "BMX", 16: "HELI", 17: "PLANE", 18: "TRAIN",
         19: "CLOTHES"}
VEHICLE_TYPES = (1, 2, 15, 16, 17, 18)       # packets with a vehicle pool index at +1


def load_bytes(data):
    if data[:8] != HEADER:
        raise ValueError("bad header %r" % data[:8])
    body = data[8:]
    return [body[i:i + BUFSZ].ljust(BUFSZ, bytes(1)) for i in range(0, len(body), BUFSZ)]


def load(path):
    return load_bytes(open(path, "rb").read())


def frames(bufs):
    """yield frames: [(type, buffer index, offset, packet bytes)]"""
    cur = []
    for bi, b in enumerate(bufs):
        off = 0
        while off < BUFSZ:
            t = b[off]
            if t == 0:
                break
            if t not in SIZES:
                raise ValueError("buf %d off %#x: unknown packet %d" % (bi, off, t))
            sz = SIZES[t]
            cur.append((t, bi, off, b[off:off + sz]))
            off += sz
            if t == 8:
                yield cur
                cur = []
    if cur:
        yield cur


def frame_info(fr):
    """(timer ms, player position, (hour, minute), (old, new, interp) weather, area)"""
    t = pos = clk = wth = area = None
    for ty, _b, _o, raw in fr:
        if ty == 9:
            t = struct.unpack_from("<I", raw, 4)[0]
        elif ty == 5:
            pos = struct.unpack_from("<3f", raw, 0x4C)
        elif ty == 6:
            clk = (raw[1], raw[2])
        elif ty == 7:
            wth = (raw[1], raw[2], struct.unpack_from("<f", raw, 4)[0])
        elif ty == 12:
            area = raw[12]
    return t, pos, clk, wth, area


def main(path):
    bufs = load(path)
    cnt = Counter()
    nfr = 0
    times = []
    for fr in frames(bufs):
        nfr += 1
        for ty, *_ in fr:
            cnt[ty] += 1
        t = frame_info(fr)[0]
        if t is not None:
            times.append(t)
    gen = cnt[5]
    print("%s: %d buffers, %d frames, %.1f s, GENERAL %d" % (os.path.basename(path), len(bufs), nfr,
          (times[-1] - times[0]) / 1000.0 if len(times) > 1 else 0, gen))
    print("  " + ", ".join("%s %d" % (NAMES[k], v) for k, v in sorted(cnt.items())))
    ok = gen == nfr and cnt[8] == nfr and all(b >= a for a, b in zip(times, times[1:]))
    print("  RESULT:", "OK" if ok else "BAD")
    return ok


if __name__ == "__main__":
    res = [main(p) for p in sys.argv[1:]]
    sys.exit(0 if all(res) else 1)
