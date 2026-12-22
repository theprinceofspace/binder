"""Test helper: make an MP4 with its index (moov) at the end, the way older tools save it."""
import struct, sys

CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts", b"udta"}

def boxes(data, start, end):
    p = start
    while p + 8 <= end:
        size, kind = struct.unpack(">I4s", data[p:p+8]); hdr = 8
        if size == 1: size = struct.unpack(">Q", data[p+8:p+16])[0]; hdr = 16
        elif size == 0: size = end - p
        yield p, size, kind, hdr
        p += size

def patch(moov, delta):
    moov = bytearray(moov)
    def walk(s, e):
        for p, size, kind, hdr in boxes(moov, s, e):
            if kind in CONTAINERS: walk(p + hdr, p + size)
            elif kind == b"stco":
                n = struct.unpack(">I", moov[p+12:p+16])[0]
                for i in range(n):
                    o = p + 16 + 4*i; v = struct.unpack(">I", moov[o:o+4])[0]
                    moov[o:o+4] = struct.pack(">I", v + delta)
            elif kind == b"co64":
                n = struct.unpack(">I", moov[p+12:p+16])[0]
                for i in range(n):
                    o = p + 16 + 8*i; v = struct.unpack(">Q", moov[o:o+8])[0]
                    moov[o:o+8] = struct.pack(">Q", v + delta)
    walk(8, len(moov))
    return bytes(moov)

src, dst = sys.argv[1], sys.argv[2]
data = open(src, "rb").read()
parts = {k: data[p:p+s] for p, s, k, h in boxes(data, 0, len(data))}
order = [k for p, s, k, h in boxes(data, 0, len(data))]
assert order.index(b"moov") < order.index(b"mdat")
moov = parts[b"moov"]
rest = b"".join(parts[k] for k in order if k not in (b"moov",))
open(dst, "wb").write(patch(moov, -len(moov)) and (lambda m: rest + m)(patch(moov, -len(moov))))
