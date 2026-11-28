"""Minimal RARC (Nintendo archive) reader: returns {path: bytes} for files. Yaz0-compressed
archives are unpacked first."""
import struct


def yaz0(d: bytes) -> bytes:
    """Unpack Yaz0: groups of 8 items led by a flag byte (MSB first); a set bit copies one
    byte, a clear bit copies a run from earlier output (12-bit distance, 4-bit length,
    or an extra length byte when the 4 bits are zero)."""
    assert d[:4] == b"Yaz0"
    size = struct.unpack_from(">I", d, 4)[0]
    out = bytearray()
    i = 16
    while len(out) < size and i < len(d):
        flags = d[i]; i += 1
        for bit in range(7, -1, -1):
            if len(out) >= size or i >= len(d):
                break
            if flags >> bit & 1:
                out.append(d[i]); i += 1
                continue
            b1, b2 = d[i], d[i + 1]; i += 2
            dist = ((b1 & 0x0F) << 8 | b2) + 1
            if b1 >> 4:
                n = (b1 >> 4) + 2
            else:
                n = d[i] + 0x12; i += 1
            src = len(out) - dist
            if dist >= n:
                out += out[src:src + n]
            else:                               # overlapping run repeats the pattern
                for k in range(n):
                    out.append(out[src + k])
    return bytes(out)


def read_barc(d: bytes):
    """BARC sequence index (JAudio 1, Super Mario Sunshine): the name of the raw sequence
    archive in Seqs/ and its entries [(name, offset, size)]. Header 0x20 bytes ('BARC----',
    unknown, count, archive name), entries 0x20 bytes (name[14], unknowns, offset, size)."""
    assert d[:4] == b"BARC"
    count = struct.unpack_from(">I", d, 12)[0]
    archive = d[16:32].split(b"\0")[0].decode("latin-1")
    out = []
    for k in range(count):
        p = 0x20 + 0x20 * k
        name = d[p:p + 14].split(b"\0")[0].decode("latin-1")
        off, size = struct.unpack_from(">II", d, p + 0x18)
        out.append((name, off, size))
    return archive, out


def read_rarc(d: bytes) -> dict:
    if d[:4] == b"Yaz0":
        d = yaz0(d)
    assert d[:4] == b"RARC"
    data_start = 0x20 + struct.unpack_from(">I", d, 0x0C)[0]
    info = 0x20
    ncount, noff, ecount, eoff, ssize, soff = struct.unpack_from(">6I", d, info)
    noff += info; eoff += info; soff += info

    def name(o):
        e = d.index(b"\0", soff + o)
        return d[soff + o:e].decode("latin-1")

    nodes = [struct.unpack_from(">4sIHHI", d, noff + 16 * i) for i in range(ncount)]
    out = {}

    def walk(ni, prefix):
        _, nameoff, _, cnt, first = nodes[ni]
        for k in range(cnt):
            eid, _, flags, _, nmo, off, size = struct.unpack_from(">HHBBHII", d, eoff + 20 * (first + k))
            nm = name(nmo)
            if flags & 0x02:
                if nm in (".", ".."):
                    continue
                walk(off, prefix + nm + "/")
            else:
                out[prefix + nm] = d[data_start + off: data_start + off + size]

    walk(0, "")
    return out
