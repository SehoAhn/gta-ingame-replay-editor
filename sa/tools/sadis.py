"""gta_sa.exe 1.0 US: mapped image + capstone helpers for RE (python -i sadis.py)."""
import re
import struct
import sys

import capstone

EXE = r"D:\GTA San Andreas\gta_sa.exe"


class Image:
    def __init__(self, path=EXE):
        d = open(path, "rb").read()
        pe = struct.unpack_from("<I", d, 0x3C)[0]
        n = struct.unpack_from("<H", d, pe + 6)[0]
        osz = struct.unpack_from("<H", d, pe + 20)[0]
        self.base = struct.unpack_from("<I", d, pe + 24 + 28)[0]
        o = pe + 24 + osz
        self.secs = []
        top = 0
        for _ in range(n):
            name = d[o:o + 8].rstrip(b"\0").decode()
            vs, va, rs, ra = struct.unpack_from("<IIII", d, o + 8)
            ch = struct.unpack_from("<I", d, o + 36)[0]
            self.secs.append((name, self.base + va, max(vs, rs), ra, rs, ch))
            top = max(top, va + max(vs, rs))
            o += 40
        self.mem = bytearray(top)
        for name, va, vs, ra, rs, ch in self.secs:
            self.mem[va - self.base:va - self.base + rs] = d[ra:ra + rs]
        self.md = capstone.Cs(capstone.CS_ARCH_X86, capstone.CS_MODE_32)
        self.md.detail = False

    def code_ranges(self):
        return [(va, va + vs) for name, va, vs, ra, rs, ch in self.secs if ch & 0x20000000]

    def rd(self, a, n):
        return bytes(self.mem[a - self.base:a - self.base + n])

    def u32(self, a):
        return struct.unpack("<I", self.rd(a, 4))[0]

    def dis(self, a, n=40):
        out = []
        for ins in self.md.disasm(self.rd(a, n * 16), a):
            out.append("%08X: %-24s %s %s" % (ins.address, ins.bytes.hex(), ins.mnemonic, ins.op_str))
            if len(out) >= n:
                break
        return "\n".join(out)

    def dis_func(self, a, maxn=400):
        """until the first ret at depth (simple: stop at ret / int3 run)"""
        out = []
        for ins in self.md.disasm(self.rd(a, maxn * 16), a):
            out.append("%08X: %s %s" % (ins.address, ins.mnemonic, ins.op_str))
            if ins.mnemonic in ("ret", "retn") or len(out) >= maxn:
                break
        return "\n".join(out)

    def calls_to(self, target):
        """E8 rel32 / E9 rel32 to target in the code sections"""
        res = []
        for lo, hi in self.code_ranges():
            m = self.mem[lo - self.base:hi - self.base]
            for i in range(len(m) - 5):
                if m[i] in (0xE8, 0xE9):
                    t = (lo + i + 5 + struct.unpack_from("<i", m, i + 1)[0]) & 0xFFFFFFFF
                    if t == target:
                        res.append((lo + i, "call" if m[i] == 0xE8 else "jmp"))
        return res

    def refs_to(self, value):
        """any 4-byte occurrence of value (immediates, operands) in code"""
        res = []
        pat = struct.pack("<I", value)
        for lo, hi in self.code_ranges():
            m = bytes(self.mem[lo - self.base:hi - self.base])
            for mm in re.finditer(re.escape(pat), m):
                res.append(lo + mm.start())
        return res

    def find(self, data, start=None, end=None):
        m = bytes(self.mem)
        res = []
        for mm in re.finditer(re.escape(data), m):
            a = self.base + mm.start()
            if (start is None or a >= start) and (end is None or a < end):
                res.append(a)
        return res

    def insn_at(self, a):
        """the instruction containing a reference at a: scan back up to 10 bytes"""
        for back in range(1, 11):
            for ins in self.md.disasm(self.rd(a - back, 16), a - back):
                if ins.address <= a < ins.address + ins.size:
                    return "%08X: %s %s" % (ins.address, ins.mnemonic, ins.op_str)
                break
        return None

    def func_start(self, a, maxback=0x4000):
        """guess: the nearest preceding address after CC/C3 padding with a typical prologue"""
        for x in range(a, a - maxback, -1):
            b = self.rd(x - 1, 1)[0]
            if b in (0xCC, 0x90, 0xC3) and self.rd(x, 1)[0] in (0x55, 0x53, 0x56, 0x57, 0x83, 0x81, 0x8B, 0x6A, 0x51, 0x64, 0xA1, 0x33, 0x68, 0xB8, 0x8A, 0x0F, 0xD9, 0xC6, 0xE8, 0x80):
                # align-ish
                return x
        return None


if __name__ == "__main__":
    img = Image()
    print([(s[0], hex(s[1]), hex(s[2])) for s in img.secs])
