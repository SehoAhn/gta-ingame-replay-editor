"""Unicorn harness for the SA ReplayEditor.dll.

The real DLL runs against a fake gta_sa.exe 1.0 US memory image. Game
functions are stubs; the replay playback is modelled in Python with the game's
semantics:
  * PlayBackThisFrameInterpolation 0x45F380 (addr *, float u, u32 *timer):
    processes the frame at *addr and advances *addr past its ENDOFFRAME;
    reading END of the status-2 slot = FinishPlayback (Mode -> 0) -> FAIL;
  * PlayBackThisFrame 0x4604A0 = Interp(&Playback, 1.0, 0), then (at
    0x156208E) ProcessLookAroundCam.
usage: emu_editor.py some.rep
"""
import math, struct
import re
import sys
import os

from unicorn import Uc, UC_ARCH_X86, UC_MODE_32, UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_ESP, UC_X86_REG_EAX, UC_X86_REG_EIP, UC_X86_REG_ECX

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from repparse import load  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
DLL = os.environ.get("RE_DLL") or os.path.join(HERE, "..", "native", "obj", "ReplayEditor.dll")   # freshly built
from repparse import SIZES, frames as _rframes  # noqa: E402

MODE, BUFSTATUS, BUFFERS = 0xA43088, 0x97FB7C, 0x97FB88
PB_OFF, PB_BASE, PB_SLOT = 0x97FB64, 0x97FB68, 0x97FB6C
STUB_BASE = 0x00300000

uc = Uc(UC_ARCH_X86, UC_MODE_32)
uc.mem_map(0x00200000, 0x00200000)          # stack + stubs
uc.mem_map(0x00400000, 0x00900000)          # game image + bss (0x400000 .. 0xD00000)
uc.mem_map(0x01550000, 0x00030000)          # .HOODLUM section (PlayBackThisFrame body)
dll = open(DLL, "rb").read()
pe = struct.unpack_from("<I", dll, 0x3C)[0]
nsec = struct.unpack_from("<H", dll, pe + 6)[0]
opt = pe + 24
base = struct.unpack_from("<I", dll, opt + 28)[0]
size_img = struct.unpack_from("<I", dll, opt + 56)[0]
uc.mem_map(base, (size_img + 0xFFF) & ~0xFFF)
uc.mem_write(base, dll[:0x400])
sec = opt + struct.unpack_from("<H", dll, pe + 20)[0]
for k in range(nsec):
    va, raw_size, raw_ptr = struct.unpack_from("<III", dll, sec + 40 * k + 12)
    uc.mem_write(base + va, dll[raw_ptr:raw_ptr + raw_size])
# export RE_Init
exp_rva = struct.unpack_from("<I", dll, opt + 96)[0]
nfun = struct.unpack_from("<I", dll, 0)[0]
def rd32(a): return struct.unpack("<I", bytes(uc.mem_read(a, 4)))[0]
def wr32(a, v): uc.mem_write(a, struct.pack("<I", v & 0xFFFFFFFF))
def rd8(a): return uc.mem_read(a, 1)[0]
def wr8(a, v): uc.mem_write(a, bytes([v & 0xFF]))
funcs = rd32(base + exp_rva + 28)
RE_INIT = base + rd32(base + funcs)

# --- stubs: every stub is a 'ret' that a code hook intercepts -------------
stubs, names = {}, {}
def stub(name, addr=None):
    if addr is None:
        addr = STUB_BASE + 16 * len(stubs)
    stubs[addr] = name
    names[name] = addr
    uc.mem_write(addr, b"\xC3")
    return addr

for n in ("GetModuleHandleA", "GetProcAddress", "VirtualProtect", "GetAsyncKeyState",
          "CreateFileA", "WriteFile", "FlushFileBuffers"):
    stub(n)
FS = {}            # fake file system: (dir, name) -> bytearray
HANDLES = {}       # handle -> [key, position]
fsstate = {"cwd": "root", "next": 0x100}
wr32(0x858068, names["GetModuleHandleA"])
wr32(0x85806C, names["GetProcAddress"])
for n, a in (("LookAround", 0x45D760), ("Display", 0x45C210),
             ("PlayFromHD", 0x460390), ("Finish", 0x45F050), ("GetPad", 0x53FB70),
             ("Trigger", 0x4600F0), ("StreamAll", 0x45D4B0), ("Interp", 0x45F380),
             ("SetScale", 0x719380), ("SetColor", 0x719430), ("SetFontStyle", 0x719490),
             ("SetWrapx", 0x7194D0), ("SetDropShadow", 0x719570), ("SetEdge", 0x719590),
             ("SetProportional", 0x7195B0), ("SetBackground", 0x7195C0), ("SetJustify", 0x719600),
             ("SetOrientation", 0x719610), ("PrintString", 0x71A700), ("FontRender", 0x719840),
             ("DrawRect", 0x727B60),
             ("CamDerived", 0x5150E0), ("RwMatrixUpdate", 0x7F18A0),
             ("RwFrameUpd", 0x7F0910), ("RwFrameUpd2", 0x7F1170),
             ("SetDirDocs", 0x538860), ("SetDir", 0x5387D0), ("OpenWrite", 0x538910),
             ("FileWrite", 0x538970), ("FileClose", 0x5389D0), ("WorldRemove", 0x563280)):
    stub(n, a)
STRW = 0x00211F00      # CFont::GetStringWidth stub: the hook stores the width, the code loads it
stub("StrWidth", 0x71A0E0); uc.mem_write(0x71A0E0, bytes([0x90, 0xD9, 0x05]) + struct.pack("<I", STRW) + bytes([0xC3]))
ALLOCS = []             # VirtualAlloc: (address, size)
WO = {}                 # fake waveOut: one device, plays in real (fake) time
def wo_update():
    WO["played"] = min(WO.get("written", 0), (state.get("ms", 1000) - WO.get("base_ms", 0)) * WO.get("hz", 44100) // 1000)
    keep = []
    for h, end in WO.get("q", []):
        if end <= WO["played"]: wr32(h + 16, (rd32(h + 16) | 1) & ~0x10)
        else: keep.append((h, end))
    WO["q"] = keep
for n in ("waveOutOpen", "waveOutPrepareHeader", "waveOutUnprepareHeader", "waveOutWrite", "waveOutReset",
          "waveOutClose", "waveOutGetPosition"):
    stub(n)
for n in ("ReadFile", "CloseHandle", "VirtualAlloc", "FindFirstFileA", "FindNextFileA", "FindClose",
          "FileTimeToLocalFileTime", "FileTimeToSystemTime", "GetFileSize", "DeleteFileA", "GetModuleFileNameA", "GetPrivateProfileIntA", "GetLocalTime", "GetPrivateProfileStringA", "VirtualFree",
          "MoveFileA", "GetKeyState", "GetModuleHandleExA"):
    stub(n)
FIND = {}
FINDDIR = {}
_kv = (os.environ.get("EMU_KEYS") or "").split(",")
INI_KEYS = dict(zip(("MENU", "SAVE", "SAVE_AS"), _kv)) if len(_kv) == 3 else {}
RAW_KEYS = dict(INI_KEYS)
def _eff(name, default):                       # like the DLL: F4..F12, else the default
    v = INI_KEYS[name].strip().upper()
    return v if re.fullmatch(r"F(1[0-2]|[4-9])", v) else default
INI_KEYS = {n: _eff(n, d) for n, d in (("MENU", "F6"), ("SAVE", "F7"), ("SAVE_AS", "F8"))} if INI_KEYS else {}
_vk = lambda n: 0x6F + int(n[1:])
KEYDUP = len(INI_KEYS) == 3 and len(set(INI_KEYS.values())) < 3
KEYMAP = {} if not INI_KEYS or KEYDUP else {0x75: _vk(INI_KEYS["MENU"]), 0x76: _vk(INI_KEYS["SAVE"]), 0x77: _vk(INI_KEYS["SAVE_AS"])}
KEYBACK = {} if not KEYMAP else {INI_KEYS["MENU"]: "F6", INI_KEYS["SAVE"]: "F7", INI_KEYS["SAVE_AS"]: "F8"}
FTIME = {}         # (dir, name) -> fake FILETIME counter (bigger = newer)
def touch(key):
    FTIME[key] = fsstate.setdefault("clock", 1000) + 1; fsstate["clock"] += 1
uc.mem_map(0x01600000, 0x0DA00000)                # VirtualAlloc arena (below the DLL)
uc.mem_write(0x859C60, b"replay.rep\0")
uc.mem_write(0x859C54, b"GtaSA29\0")
uc.mem_write(0x858B54, b"\0")
wr32(0x46039C, 0x859C60)                            # PlayReplayFromHD file name operand
stub("timeGetTime")
# PlayBackThisFrame 0x4604A0: jmp 0x1562050: Python core (Interp(&Playback, 1, 0));
# unless the end was reached, call ProcessLookAroundCam at 0x156208E
core = stub("PlaybackThisFrame")
uc.mem_write(0x4604A0, bytes([0xE9]) + struct.pack("<i", 0x1562050 - (0x4604A0 + 5)))
uc.mem_write(0x1562050, bytes([0xE8]) + struct.pack("<i", core - (0x1562050 + 5)))
uc.mem_write(0x1562055, b"\x84\xC0\x74\x01\xC3")          # test al,al; jz +1; ret
uc.mem_write(0x156205A, bytes([0xE9]) + struct.pack("<i", 0x156208E - (0x156205A + 5)))
uc.mem_write(0x156208E, bytes([0xE8]) + struct.pack("<i", 0x45D760 - (0x156208E + 5)) + bytes([0xC3]))
wr32(0x858310, names["timeGetTime"])
# Scene.camera -> fake RwCamera whose +4 is a fake RwFrame
RWCAM, RWFRAME = 0x00390000, 0x00391000
wr32(0xC1703C, RWCAM); wr32(RWCAM + 4, RWFRAME)

def call_rel(site, target):
    uc.mem_write(site, b"\xE8" + struct.pack("<i", target - (site + 5)))
# CReplay::Update stub: if Mode == 1 -> call PlaybackThisFrame through site 0x460560
upd = bytes([0x80, 0x3D]) + struct.pack("<I", MODE) + b"\x01"     # cmp byte [MODE],1
upd += b"\x75" + bytes([0x05])                                     # jne +5 -> ret
uc.mem_write(0x460500, upd)
uc.mem_write(0x460500 + len(upd), b"\xE9" + struct.pack("<i", 0x460560 - (0x460500 + len(upd) + 5)))
uc.mem_write(0x460500 + len(upd) + 5, b"\xC3")
call_rel(0x460560, 0x4604A0); uc.mem_write(0x460565, b"\xC3")
call_rel(0x53C090, 0x460500); uc.mem_write(0x53C095, b"\xF4")       # hlt
call_rel(0x53E28E, 0x45C210); uc.mem_write(0x53E293, b"\xF4")
# CGame::Process: if (ShouldStandardCameraBeProcessed()) TheCamera.Process()
call_rel(0x53C0F6, 0x45C440); uc.mem_write(0x53C0FB, b"\xF4")
# game exit: call CGame::ShutDown 0x53C900 at 0x748E6B (ShutDown itself = ret here)
call_rel(0x748E6B, 0x53C900); uc.mem_write(0x53C900, b"\xC3")
# PlayBackThisFrameInterpolation PED_HEADER: call DealWithNewPedPacket 0x45CEA0 (pkt, 0, 0) at 0x45FC60
call_rel(0x45FC60, 0x45CEA0)
stub("NewPed", 0x45CEA0)
stub("RestoreClothes", 0x45C7D0); stub("RebuildPlayer", 0x5A82C0)
# RW iterators copied from gta_sa.exe (self-contained loops)
sys.path.insert(0, HERE)
from sadis import Image as _SaImage  # noqa: E402
_exe = _SaImage()
uc.mem_write(0x74C790, _exe.rd(0x74C790, 0x3E))           # RpGeometryForAllMaterials
uc.mem_write(0x749B70, _exe.rd(0x749B70, 0x39))           # RpClumpForAllAtomics
# AtomicDefaultRenderCallBack 0x7491C0: push esi; mov esi, [esp+8]; (body = stub at +5) pop esi; ret
uc.mem_write(0x7491C0, bytes.fromhex("568b742408"))
stub("AtomBody", 0x7491C5); uc.mem_write(0x7491C5, bytes.fromhex("5ec3"))
# CVehicle::SetupRender: call SetEditableMaterials 0x4C8430 (cdecl clump) at 0x6D662B
call_rel(0x6D662B, 0x4C8430); stub("EditMat", 0x4C8430)
for n, a in (("StreamOpen", 0x7ECEF0), ("StreamFind", 0x7ED2D0), ("TxdRead", 0x730FC0), ("StreamClose", 0x7ECE20),
             ("GetModelInfo", 0x4C5940), ("RequestModel", 0x4087E0), ("LoadRequested", 0x40EA10),
             ("TxdPush", 0x7316A0), ("TxdPop", 0x7316B0), ("TxdSetCur", 0x7319C0), ("TxdAddRef", 0x731A00),
             ("TxdRemRef", 0x731A70), ("LoadClump", 0x5372D0), ("ClumpDestroy", 0x74A310)):
    stub(n, a)
uc.mem_write(0x38D480, b"\xB0\x06\xC3")                    # fake vehicle model info: GetModelType -> 6
MI_DELETE = stub("MiDelete")                              # its DeleteRwObject (thiscall)
# TriggerPlayback 0x156D59A / 0x156D5B5: call CCamera::Fade 0x50AC20 (black, then fade in)
FADE_CALLS = (0x156D59A, 0x156D5B5)
for a in FADE_CALLS: call_rel(a, 0x50AC20)
def fade_bytes(): return [bytes(uc.mem_read(a, 5)) for a in FADE_CALLS]
FADE_ORIG = fade_bytes()
# CGame::Process: call CMenuManager::Process 0x57B440 (thiscall, no args) at 0x53BF44
call_rel(0x53BF44, 0x57B440); uc.mem_write(0x57B440, b"\xC3")
stub("StdCam", 0x45C440)
STDCAM_POS = (9999.0, 9999.0, 9999.0)   # what the live car camera would show
wr8(0x8A6160, 1)                                    # replays enabled (CReplay::Update checks it)
wr32(0xC17044, 1920); wr32(0xC17048, 1080)          # screen size
pad_area = 0x00380000
# CPools: ped / vehicle pool structs {objects, flags, size}, every slot free (flag 0x80)
PEDPOOL, VEHPOOL = 0x00384000, 0x00384100
wr32(PEDPOOL, 0x00500000); wr32(PEDPOOL + 4, 0x00384200); wr32(PEDPOOL + 8, 140)
wr32(VEHPOOL, 0x00600000); wr32(VEHPOOL + 4, 0x00384400); wr32(VEHPOOL + 8, 110)
uc.mem_write(0x00384200, b"\x80" * 140); uc.mem_write(0x00384400, b"\x80" * 110)
wr32(0xB74490, PEDPOOL); wr32(0xB74494, VEHPOOL)

keys = set()
SMOOTH = int(os.environ.get("EMU_SMOOTH", "1"))          # [Playback] SMOOTH
state = {"finished": False, "plays": 0, "text": [], "timers": [], "streams": 0}
rep_bufs = load(sys.argv[1])
loaded = {"bufs": rep_bufs, "name": None}
FS[("docs", "replay.rep")] = bytearray(open(sys.argv[1], "rb").read()); touch(("docs", "replay.rep"))
FS[("docs", "old.rep")] = bytearray(open(sys.argv[1], "rb").read()); FTIME[("docs", "old.rep")] = 5
FS[("docs", "notes.txt")] = bytearray(b"x"); touch(("docs", "notes.txt"))
LONG = len(FS[("docs", "replay.rep")]) > 8 + 8 * 100000      # > 8 buffers: window player, no game loader
def loaded_by(name):
    return (LONG and state.get("triggers", 0) > 0) or loaded["name"] == name

# optional model of the game's entities (ENT["on"]): a packet creates the entity when its pool
# slot is free, else it goes into whatever is there - "bad" collects packets for another model
ENT = {"on": False, "bad": [], "dels": 0, "leak": []}
ENT_VT, VOBJ, POBJ = 0x00387F00, 0x00600000, 0x00650000
ENT_DELETE = stub("EntDelete")
def ent_reset():
    uc.mem_write(rd32(VEHPOOL + 4), b"\x80" * 110); uc.mem_write(rd32(PEDPOOL + 4), b"\x80" * 140)
def ent_frame(pk):
    vo, vf, po, pf = rd32(VEHPOOL), rd32(VEHPOOL + 4), rd32(PEDPOOL), rd32(PEDPOOL + 4)
    s16 = lambda r, o: struct.unpack_from("<h", r, o)[0]
    def new(a, size, flag, model):
        uc.mem_write(a, bytes(size)); wr32(a, ENT_VT); uc.mem_write(a + 0x22, struct.pack("<h", model)); wr8(flag, 0)
    seen = set()
    for r in pk:
        t = r[0]
        if t in (1, 2, 15, 16, 17, 18):
            i = rd32(0x97F680 + 4 * r[1]); a = vo + i * 0xA18; seen.add(i)
            if rd8(vf + i) & 0x80: new(a, 0xA18, vf + i, s16(r, 0x1A))
            elif s16(bytes(uc.mem_read(a + 0x22, 2)), 0) != s16(r, 0x1A): ENT["bad"].append((t, r[1], s16(r, 0x1A)))
            if t == 18:                                # 0x45CDB0: only links that are not 0
                for o, fo in ((0x40, 0x5D0), (0x44, 0x5D4)):
                    l = struct.unpack_from("<I", r, o)[0]
                    if l:
                        j = rd32(0x97F67C + 4 * l)
                        wr32(a + fo, 0 if rd8(vf + j) & 0x80 else vo + j * 0xA18)
        elif t == 3:
            i = rd32(0x97F838 + 4 * r[1]); a = po + i * 0x7C4
            if rd8(pf + i) & 0x80: new(a, 0x7C4, pf + i, s16(r, 2)); wr32(a + 0x598, r[4])
            elif s16(bytes(uc.mem_read(a + 0x22, 2)), 0) != s16(r, 2): ENT["bad"].append((t, r[1], s16(r, 2)))
        elif t == 4:
            i = rd32(0x97F838 + 4 * r[1])
            if rd8(pf + i) & 0x80: ENT["bad"].append((t, r[1], "no ped"))
        elif t == 13 or t == 14:
            i = rd32((0x97F680 if t == 13 else 0x97F838) + 4 * s16(r, 2))
            if i < 140: wr8((vf if t == 13 else pf) + i, 0x80)
    ENT["leak"] = [i for i in range(110) if not rd8(vf + i) & 0x80 and i not in seen]
def ent_free(a):
    for pool, size, n in ((VEHPOOL, 0xA18, 110), (PEDPOOL, 0x7C4, 140)):
        i, m = divmod(a - rd32(pool), size)
        if m == 0 and 0 <= i < n:
            wr8(rd32(pool + 4) + i, 0x80); ENT["dels"] += 1
            return
    ENT["bad"].append(("delete", hex(a)))

VLIVE = {}          # vehicle index -> last play count with a packet (DELETED_VEH removes)
def interp(addr):
    """PlayBackThisFrameInterpolation 0x45F380 on the address {off, base, slot}
    at addr: plays the frame there and advances the address past its
    ENDOFFRAME. Returns (end reached, the frame's TIMER)."""
    off, slot, base = rd32(addr), rd8(addr + 8), rd32(addr + 4)
    tm = None
    pk = []
    b = bytes(uc.mem_read(base, 100000))
    while True:
        t = b[off] if off < 100000 else 0
        if t == 0:
            if rd8(BUFSTATUS + slot) == 2:                 # FinishPlayback
                state["finished"] = True; wr8(MODE, 0)
                return True, tm
            slot = (slot + 1) & 7; off = 0
            b = bytes(uc.mem_read(BUFFERS + slot * 100000, 100000))
            continue
        if t not in SIZES:
            raise RuntimeError("playback: bad packet %d in slot %d at %d" % (t, slot, off))
        if t == 9 and tm is None: tm = struct.unpack_from("<I", b, off + 4)[0]
        if t in (1, 2, 15, 16, 17, 18): VLIVE[b[off + 1]] = state["plays"]       # the game's vehicles
        elif t == 13: VLIVE.pop(struct.unpack_from("<h", b, off + 2)[0], None)
        pk.append(b[off:off + SIZES[t]])
        off += SIZES[t]
        if t == 8:
            break
    if ENT["on"]: ent_frame(pk)
    wr32(addr, off); wr32(addr + 4, BUFFERS + slot * 100000); wr8(addr + 8, slot)
    return False, tm

def playback():
    """PlayBackThisFrame: Interp(&Playback, 1.0, 0); al = end reached"""
    state["plays"] += 1
    end, tm = interp(PB_OFF)
    if not end: state["timers"].append(tm)
    return 1 if end else 0

def play_from_hd():
    import tempfile
    state["fade_at_trigger"] = fade_bytes()
    name = read_cstr(rd32(0x46039C))
    data = FS.get(("docs", name))
    state["loads"] = state.get("loads", []) + [name]
    if data is None:
        return
    tmpf = os.path.join(tempfile.gettempdir(), "emu_load_%d.rep" % os.getpid())   # parallel runs
    open(tmpf, "wb").write(bytes(data))
    bufs = load(tmpf); os.remove(tmpf)
    loaded["bufs"], loaded["name"] = bufs, name
    for i in range(8):
        wr8(BUFSTATUS + i, 0)
    for i, b in enumerate(bufs):
        uc.mem_write(BUFFERS + i * 100000, bytes(b) + bytes(100000 - len(b)))
        wr8(BUFSTATUS + i, 1)
    wr8(BUFSTATUS + len(bufs) - 1, 2)
    # TriggerPlayback: first slot after the current one with status 1/2
    s = len(bufs) - 1
    s = (s + 1) & 7
    while rd8(BUFSTATUS + s) not in (1, 2):
        s = (s + 1) & 7
    wr8(MODE, 1)
    wr32(PB_OFF, 0); wr8(PB_SLOT, s); wr32(PB_BASE, BUFFERS + s * 100000)
    game_maps(bufs)

def game_maps(bufs):
    """TriggerPlayback 0x45EFA0 / 0x45EF20: recorded indices found in the slots -> free pool slots in order"""
    uv, up = set(), set()
    for fr in _rframes(bufs):
        for t, _b, _o, raw in fr:
            if t in (1, 2, 15, 16, 17, 18): uv.add(raw[1])
            elif t in (3, 4): up.add(raw[1])
            if t == 4 and raw[3]: uv.add(raw[3] - 1)
    for base, n, used in ((0x97F680, 110, uv), (0x97F838, 140, up)):
        m = [-1] * n
        for slot, r in enumerate(sorted(used)):
            if r < n: m[r] = slot
        uc.mem_write(base, struct.pack("<%di" % n, *m))

def read_cstr(a, wide=False):
    out = []
    while True:
        if wide:
            c = struct.unpack("<H", bytes(uc.mem_read(a, 2)))[0]; a += 2
        else:
            c = rd8(a); a += 1
        if not c:
            return "".join(out)
        out.append(chr(c))

def on_code(u, addr, size, _):
    name = stubs.get(addr)
    if not name:
        return
    esp = u.reg_read(UC_X86_REG_ESP)
    arg = lambda i: rd32(esp + 4 + 4 * i)
    ret, pop = 0, 0
    if name == "GetModuleHandleA": ret, pop = 0x7000, 4
    elif name == "GetProcAddress": ret, pop = names.get(read_cstr(arg(1)), 0), 8
    elif name == "VirtualProtect": wr32(arg(3), 0x20); ret, pop = 1, 16
    elif name == "GetAsyncKeyState": ret, pop = (0x8000 if arg(0) in keys else 0), 4
    elif name == "CreateFileA":
        key = (fsstate["cwd"], read_cstr(arg(0)))
        if arg(4) == 3 and key not in FS:
            ret = 0xFFFFFFFF
        else:
            if arg(4) == 2 or key not in FS:
                FS[key] = bytearray(); touch(key)
            fsstate["next"] += 1; ret = fsstate["next"]; HANDLES[ret] = [key, 0]
        pop = 28
    elif name == "WriteFile":
        h = HANDLES.get(arg(0))
        data = bytes(uc.mem_read(arg(1), arg(2)))
        if h: FS[h[0]] += data
        if arg(3): wr32(arg(3), arg(2))
        ret, pop = 1, 20
    elif name == "ReadFile":
        h = HANDLES[arg(0)]
        data = FS[h[0]][h[1]:h[1] + arg(2)]; h[1] += len(data)
        uc.mem_write(arg(1), bytes(data)); wr32(arg(3), len(data))
        ret, pop = 1, 20
    elif name == "CloseHandle": HANDLES.pop(arg(0), None); ret, pop = 1, 4
    elif name == "FindFirstFileA" or name == "FindNextFileA":
        if name == "FindFirstFileA":
            pat = read_cstr(arg(0))
            d = pat[:pat.rfind("\\") + 1] if "\\" in pat else ""
            if "*" in pat:
                ext = pat[pat.index("*") + 1:].lower()
                lst = sorted(k for k in FS if k[0] == fsstate["cwd"] and k[1].lower().startswith(d.lower())
                             and "\\" not in k[1][len(d):] and k[1].lower().endswith(ext))
            else:
                lst = [k for k in FS if k[0] == fsstate["cwd"] and k[1].lower() == pat.lower()]
            fsstate["next"] += 1; h = fsstate["next"]; FIND[h] = lst; FINDDIR[h] = d
        else:
            h = arg(0)
        lst = FIND.get(h, [])
        if not lst:
            ret = 0xFFFFFFFF if name == "FindFirstFileA" else 0
        else:
            k = lst.pop(0); d = arg(1)
            uc.mem_write(d, bytes(320))
            wr32(d, 0x20); wr32(d + 20, FTIME.get(k, 0)); wr32(d + 24, 0); wr32(d + 32, len(FS[k]))
            uc.mem_write(d + 44, k[1][len(FINDDIR.get(h, "")):].encode("latin-1") + b"\0")
            ret = h if name == "FindFirstFileA" else 1
        pop = 8
    elif name == "GetModuleFileNameA":
        nm = b"D:\\Games\\GTA San Andreas\\gta_sa.exe\0"; uc.mem_write(arg(1), nm); ret, pop = len(nm) - 1, 12
    elif name == "GetPrivateProfileStringA":
        key = read_cstr(arg(1)); val = RAW_KEYS.get(key) if read_cstr(arg(0)) == "Keys" else None
        v = (val if val is not None else read_cstr(arg(2))).encode("latin-1")[:arg(4) - 1]
        uc.mem_write(arg(3), v + b"\0"); ret, pop = len(v), 24
    elif name == "GetPrivateProfileIntA":
        state["ini_path"] = read_cstr(arg(3)); pop = 16
        kname = read_cstr(arg(1))
        ret = SMOOTH if kname == "SMOOTH" else state.get("ini_font", arg(2)) if kname == "FONT_SCALE" else arg(2)
    elif name == "SetScale":
        state["scales"].append(struct.unpack("<f", bytes(uc.mem_read(esp + 4, 4)))[0]); state["fsx"] = state["scales"][-1]
    elif name == "DeleteFileA":
        k = (fsstate["cwd"], read_cstr(arg(0))); ret = 1 if FS.pop(k, None) is not None else 0; pop = 4
    elif name == "GetLocalTime":
        c = state.get("lt", 0); state["lt"] = c + 1
        uc.mem_write(arg(0), struct.pack("<8H", 2026, 11, 2, 17, 15, 30 + c // 60, c % 60, 0)); pop = 4
    elif name == "GetFileSize":
        h = HANDLES.get(arg(0)); ret, pop = (len(FS[h[0]]) if h else 0xFFFFFFFF), 8
    elif name == "FindClose": FIND.pop(arg(0), None); ret, pop = 1, 4
    elif name == "FileTimeToLocalFileTime": uc.mem_write(arg(1), bytes(uc.mem_read(arg(0), 8))); ret, pop = 1, 8
    elif name == "FileTimeToSystemTime":
        lo = rd32(arg(0))
        uc.mem_write(arg(1), struct.pack("<8H", 2026, 11, 0, 15, 17, lo % 60, 0, 0)); ret, pop = 1, 8
    elif name == "VirtualFree": ret, pop = 1, 12          # bump allocator: nothing to give back
    elif name == "MoveFileA":                              # fails if the new name exists (other than itself)
        a = (fsstate["cwd"], read_cstr(arg(0))); b = (fsstate["cwd"], read_cstr(arg(1)))
        clash = [k for k in FS if k[0] == b[0] and k[1].lower() == b[1].lower() and k != a]
        ret = 0
        if a in FS and not clash:
            FS[b] = FS.pop(a); FTIME[b] = FTIME.pop(a, 0); ret = 1
        pop = 8
    elif name == "GetKeyState": ret, pop = 0, 4             # Caps Lock off
    elif name == "GetModuleHandleExA": wr32(arg(2), 0x10000000); state["pinned"] = arg(0); ret, pop = 1, 12
    elif name == "VirtualAlloc":
        ret = fsstate.setdefault("arena", 0x01600000); fsstate["arena"] += (arg(1) + 0xFFFF) & ~0xFFFF; pop = 16
        ALLOCS.append((ret, arg(1)))
    elif name == "SetDirDocs": fsstate["cwd"] = "docs"
    elif name == "SetDir": fsstate["cwd"] = "root" if read_cstr(arg(0)) == "" else read_cstr(arg(0))
    elif name == "OpenWrite":
        key = (fsstate["cwd"], read_cstr(arg(0)))
        FS[key] = bytearray(); touch(key); fsstate["next"] += 1; ret = fsstate["next"]; HANDLES[ret] = [key, 0]
    elif name == "FileWrite":
        FS[HANDLES[arg(0)][0]] += bytes(uc.mem_read(arg(1), arg(2))); ret = arg(2)
    elif name == "FileClose": HANDLES.pop(arg(0), None)
    elif name == "FlushFileBuffers": ret, pop = 1, 4
    elif name == "timeGetTime": ret = state.setdefault("ms", 1000)
    elif name == "LookAround": state["look"] = state.get("look", 0) + 1
    elif name == "PlaybackThisFrame": ret = playback()
    elif name == "Interp":                                  # cdecl (addr *, float u, u32 *timer)
        state["partial"] = state.get("partial", 0) + 1
        state["interp_at"] = (rd8(arg(0) + 8), rd32(arg(0)), struct.unpack("<f", bytes(uc.mem_read(esp + 8, 4)))[0])
        state["interp_buf"] = bytes(uc.mem_read(rd32(arg(0) + 4) + rd32(arg(0)), 4096))
        end, tm = interp(arg(0))
        if arg(2) and tm is not None: wr32(arg(2), tm)
        ret = 1 if end else 0
    elif name == "CamDerived": pop = 8                       # thiscall (bool, bool)
    elif name == "NewPed": state["newped"] = (arg(0), arg(1), arg(2))
    elif name == "RestoreClothes": state.setdefault("dress", []).append(("desc", arg(0), bytes(uc.mem_read(arg(1), 120))))
    elif name == "RebuildPlayer": state.setdefault("dress", []).append(("rebuild", arg(0), arg(1)))
    elif name == "AtomBody":                                 # what is drawn: the material's texture now
        state["drawn_tex"] = rd32(rd32(rd32(rd32(rd32(esp + 8) + 0x18) + 0x20)))   # [esp] esi, [esp+4] ret, [esp+8] atomic
    elif name == "EditMat":
        state["editmat"] = bytes(uc.mem_read(0xB4E480, 128 * 4))
    elif name == "StreamOpen":
        nm = read_cstr(arg(2)); key = (fsstate["cwd"], nm)
        ret = 0x388F00 if key in FS else 0; state["txd_open"] = nm
    elif name == "StreamFind": ret = 1
    elif name == "TxdRead": ret = FAKE_TXD
    elif name == "GetModelInfo":
        nm = read_cstr(arg(0)); mid = DFF_MODELS.get(nm.lower())
        if mid is not None: wr32(arg(1), mid)
        ret = rd32(0xA9B0C8 + 4 * mid) if mid is not None else 0; state["getmi"] = nm
    elif name == "TxdSetCur": state["txdcur"] = arg(0)
    elif name == "LoadClump":                                # reads the clump, the copy's SetClump
        mi = rd32(0xA9B0C8 + 4 * arg(1)); wr32(mi + 0x1C, 0x38D800); state["loadclump"] = (arg(0), arg(1), state.get("txdcur")); ret = 1
    elif name == "MiDelete": state["mi_deleted"] = u.reg_read(UC_X86_REG_ECX); wr32(u.reg_read(UC_X86_REG_ECX) + 0x1C, 0)
    elif name == "StdCam":   # game: playback + player in a vehicle + look-around idle -> 1
        ret = 1 if rd8(MODE) != 1 or rd32(0x97FAD0) == 0 else 0
    elif name == "PlayFromHD": play_from_hd()
    elif name == "EntDelete": ent_free(u.reg_read(UC_X86_REG_ECX)); pop = 4
    elif name == "Trigger":       # CReplay::TriggerPlayback: Mode 1, first slot after the status-2 one
        st = [rd8(BUFSTATUS + i) for i in range(8)]
        s2 = st.index(2); sl = (s2 + 1) & 7
        while st[sl] not in (1, 2): sl = (sl + 1) & 7
        wr8(MODE, 1)
        wr32(PB_OFF, 0); wr8(PB_SLOT, sl); wr32(PB_BASE, BUFFERS + sl * 100000)
        state["triggers"] = state.get("triggers", 0) + 1
        state["fade_at_trigger"] = fade_bytes()
        uc.mem_write(0x97F680, b"\xff" * (4 * 110)); uc.mem_write(0x97F838, b"\xff" * (4 * 140))   # maps: none yet
    elif name == "StreamAll": state["streams"] += 1
    elif name == "Finish": wr8(MODE, 0)
    elif name == "GetPad": ret = pad_area
    elif name == "StrWidth":     # fake metric: 10 units per letter at the current scale
        t = read_cstr(arg(0)); uc.mem_write(STRW, struct.pack("<f", 10.0 * len(t) * state.get("fsx", 1.0)))
        state.setdefault("widths", []).append(t)
    elif name == "DrawRect":
        rc = struct.unpack("<4f", bytes(uc.mem_read(arg(0), 16))); col = bytes(uc.mem_read(arg(1), 4))
        state.setdefault("rects", []).append((rc, col))
    elif name == "waveOutOpen":
        f = bytes(uc.mem_read(arg(2), 18)); fmt = struct.unpack("<HHIIHHH", f)
        WO.update(open=1, fmt=fmt, hz=fmt[2], q=[], written=0, base_ms=state.get("ms", 1000), blocks=[])
        WO["opens"] = WO.get("opens", 0) + 1; wr32(arg(0), 0x7700); ret, pop = 0, 24
    elif name in ("waveOutPrepareHeader", "waveOutUnprepareHeader"):
        h = arg(1); fl = rd32(h + 16); wr32(h + 16, (fl | 2) if name == "waveOutPrepareHeader" else (fl & ~2)); ret, pop = 0, 12
    elif name == "waveOutWrite":
        h = arg(1); ln = rd32(h + 4); data = bytes(uc.mem_read(rd32(h), ln)); wo_update()
        WO["q"].append((h, WO["written"] + ln // 4)); WO["written"] += ln // 4
        WO["blocks"].append((state.get("ms", 1000), WO.get("resets", 0), data)); WO["blocks"] = WO["blocks"][-40:]
        wr32(h + 16, (rd32(h + 16) & ~1) | 0x10); WO["writes"] = WO.get("writes", 0) + 1; ret, pop = 0, 12
    elif name == "waveOutReset":
        for h, _ in WO.get("q", []): wr32(h + 16, (rd32(h + 16) | 1) & ~0x10)
        WO.update(q=[], written=0, base_ms=state.get("ms", 1000)); WO["resets"] = WO.get("resets", 0) + 1; ret, pop = 0, 4
    elif name == "waveOutClose": WO["open"] = 0; ret, pop = 0, 4
    elif name == "waveOutGetPosition":
        wo_update(); wr32(arg(1), 2); wr32(arg(1) + 4, WO["played"]); ret, pop = 0, 12
    elif name == "PrintString":
        t = read_cstr(arg(2)); state["raw"].append(t)
        if t.endswith(" "): state["trail"] = t
        state.setdefault("prints", []).append((struct.unpack("<f", struct.pack("<I", arg(0)))[0], t, len(state.get("rects", [])), state.get("fsx", 1.0)))
        state["text"].append(re.sub(r"\bF(1[0-2]|[4-9])\b", lambda m: KEYBACK.get(m.group(0), m.group(0)), t) if KEYBACK else t)
    u.reg_write(UC_X86_REG_EAX, ret)
    if pop:   # stdcall: emulate 'ret pop'
        r = rd32(esp)
        u.reg_write(UC_X86_REG_ESP, esp + 4 + pop)
        u.reg_write(UC_X86_REG_EIP, r)

# one hook per stub address: a hook over the whole game code called Python for
# every instruction there (most of the run time)
# font setters the tests never look at: their stub is a plain "ret", no hook
NOHOOK = {"GetAsyncKeyState", "SetOrientation", "SetJustify", "SetBackground", "SetProportional", "SetDropShadow",
          "SetEdge", "FontRender"}
for _a in [a for a in stubs if stubs[a] not in NOHOOK]: uc.hook_add(UC_HOOK_CODE, on_code, begin=_a, end=_a)
# GetAsyncKeyState runs as x86 code on a key table (it is called ~60 times a
# game frame; a Python hook for each call was slow). The table is written
# from `keys` before every emulation.
KEYTAB, KEYFN = 0x00280100, 0x00280000
uc.mem_write(KEYFN, bytes([0x8B, 0x44, 0x24, 0x04, 0x25, 0xFF, 0, 0, 0, 0x0F, 0xB7, 0x04, 0x45]) + struct.pack("<I", KEYTAB)
             + bytes([0xC2, 0x04, 0x00]))           # mov eax,[esp+4]; and eax,0xFF; movzx eax,word [KEYTAB+eax*2]; ret 4
uc.mem_write(names["GetAsyncKeyState"], bytes([0xE9]) + struct.pack("<i", KEYFN - (names["GetAsyncKeyState"] + 5)))
_emu_start = uc.emu_start
def _emu_keys(begin, until, *a, **k):
    t = bytearray(512)
    for vk in keys:
        if 0 <= vk < 256: t[2 * vk + 1] = 0x80
    uc.mem_write(KEYTAB, bytes(t))
    return _emu_start(begin, until, *a, **k)
uc.emu_start = _emu_keys
STACK = 0x003F0000

def call(addr, until):
    uc.reg_write(UC_X86_REG_ESP, STACK)
    uc.emu_start(addr, until)

def ret_call(addr):
    uc.reg_write(UC_X86_REG_ESP, STACK)
    wr32(STACK, 0x00210000); uc.mem_write(0x00210000, b"\xF4")
    uc.emu_start(addr, 0x00210000)
    return uc.reg_read(UC_X86_REG_EAX)

def frame(press=()):
    state["ms"] = state.get("ms", 1000) + 33
    keys.clear(); keys.update(KEYMAP.get(k, k) for k in press)
    state["text"] = []; state["raw"] = []
    state["scales"] = []; state["rects"] = []; state["prints"] = []; state["widths"] = []
    call(0x53C090, 0x53C095)
    call(0x53C0F6, 0x53C0FB)
    state["stdcam"] = uc.reg_read(UC_X86_REG_EAX) & 0xFF
    if state["stdcam"] and rd8(MODE) == 1:     # CCamera::Process overwrites the camera
        for k, v in enumerate(STDCAM_POS): uc.mem_write(0xB6F9CC + 4 * k, struct.pack("<f", v))
    call(0x53E28E, 0x53E293)

# ---- frame table (Python) for expectations --------------------------------
from repparse import frames as pframes  # noqa: E402
NFR = sum(1 for _ in pframes(rep_bufs))
_T = [struct.unpack_from("<I", raw, 4)[0] for f in pframes(rep_bufs) for t, _b, _o, raw in f if t == 9]
CT = [-(_T[1] - _T[0])] + [_T[i - 1] - _T[0] for i in range(1, len(_T))]   # SMOOTH: positions are of the previous TIMER
def _retime(CT, P):                                        # = ct_retime in the DLL
    n = len(CT); W, L = 6, 40
    d = [math.dist(P[i], P[i + 1]) for i in range(n - 1)]
    dt = [CT[i + 1] - CT[i] for i in range(n - 1)]
    cut = [dt[q] <= 0 or d[q] > dt[q] * 0.15 for q in range(n - 1)]
    rt = [CT[0]]
    for i in range(n - 1):
        D = T = 0; j = i
        while j >= 0 and j >= i - W and not cut[j]: D += d[j]; T += dt[j]; j -= 1
        j = i + 1
        while j + 1 < n and j <= i + W and not cut[j]: D += d[j]; T += dt[j]; j += 1
        v = D / T if T > 0 else 0
        st = dt[i]
        if not cut[i] and v > 0.002 and d[i] > 0: st = min(max(d[i] / v, 0.4 * dt[i]), 2.5 * dt[i])
        rt.append(rt[-1] + st)
    e = [0]
    for i in range(n): e.append(e[-1] + rt[i] - CT[i])
    out = []
    for i in range(n):
        lo, hi = max(0, i - L), min(n, i + L + 1)
        out.append(rt[i] - (e[hi] - e[lo]) / (hi - lo))
    for k in range(1, n):
        if out[k] < out[k - 1] + 1: out[k] = out[k - 1] + 1
    return out
_P = [struct.unpack_from("<3f", raw, 0x4C) for f in pframes(rep_bufs) for t, _b, _o, raw in f if t == 5]
if SMOOTH and len(_P) == len(CT): CT = _retime(CT, _P)
def ct_index(ms):                                           # frame shown at clock ms (SMOOTH)
    i = 0
    while i + 1 < len(CT) and CT[i + 1] <= ms: i += 1
    return i
def tpos(x):                                                # fractional frame -> time (frame number when not SMOOTH)
    if not SMOOTH: return x
    a = int(x)
    return CT[a] if a + 1 >= len(CT) else CT[a] + (CT[a + 1] - CT[a]) * (x - a)
def seg_u(t, fa, fb): return (tpos(t) - tpos(fa)) / (tpos(fb) - tpos(fa))

def status_line():
    for t in state["text"]:
        if t.startswith("PAUSED") or t.startswith("PLAYING"):
            return t
    return None

def shown():
    s = status_line()
    return int(s.split("FRAME ")[1].split(" /")[0]) - 1 if s else None

def list_names():
    return [t for t in state["text"] if t.lower().endswith((".rep", ".prj", ".mp3")) and not t.startswith("PROJECT")]

def open_from_menu(mode, name):
    """F6 -> OPEN (mode 0) / PLAY (mode 1) -> file list -> name -> Enter"""
    frame([0x75]); frame()
    if mode == 1: frame([0x28]); frame()
    frame([0x0D]); frame()
    names = list_names()
    idx = names.index(name)
    for _ in range(idx): frame([0x28]); frame()
    frame([0x0D]); frame()
    return names

def exit_ed():
    frame([0x75]); frame()

fails = []
def check(cond, what):
    print(("  ok   " if cond else "  FAIL ") + what)
    if not cond:
        fails.append(what)

def toast_with(prefix):
    return [t for t in state["text"] if t.startswith(prefix)]
print("RE_Init ->", ret_call(RE_INIT), "| second call ->", ret_call(RE_INIT))
check(state.get("pinned") == 5, "RE_Init pins the DLL (CLEO 4 frees script libraries on reset)")
def new_ped(pkt):                                  # what the playback does: DealWithNewPedPacket(pkt, 0, 0)
    a = 0x00386000
    uc.mem_write(a, pkt)
    uc.reg_write(UC_X86_REG_ESP, STACK - 12)
    wr32(STACK - 12, a); wr32(STACK - 8, 0); wr32(STACK - 4, 0)
    state["newped"] = None
    uc.emu_start(0x45FC60, 0x45FC65)
    return state["newped"], uc.reg_read(UC_X86_REG_ESP) == STACK - 12
hdr_player = bytes([3, 5, 0, 0, 0, 0, 0, 0]) + bytes([19]) + bytes(119)
hdr_civ = bytes([3, 6, 7, 0, 4, 0, 0, 0]) + bytes([4]) + bytes(51)
r, ok = new_ped(hdr_player)
check(ok and r == (0x00386000, 0, 0x00386008), "sub player PED_HEADER: the CLOTHES packet after it is passed %s" % (r,))
r, ok = new_ped(hdr_civ)
check(ok and r == (0x00386000, 0, 0), "civilian PED_HEADER: passed unchanged %s" % (r,))
r, ok = new_ped(bytes([3, 5, 0, 0, 0, 0, 0, 0]) + bytes([4]) + bytes(51))
check(ok and r is None, "player PED_HEADER without CLOTHES: not created (would crash)")
if os.environ.get("EMU_KEYS"):
    lg = bytes(FS.get(("root", "CLEO\ReplayEditor\ReplayEditor.log"), b"")).decode("latin-1")
    print("  log:", [l for l in lg.splitlines() if l.startswith("keys:") or "keys:" in l])
if KEYDUP:
    # duplicate keys: the menu key only shows the error, nothing opens
    for _ in range(3): frame()
    frame([0x75])
    check(any(t.startswith("KEY SETTING ERROR: THE SAME KEY IS SET TWICE") for t in state["raw"]),
          "duplicate keys: menu key shows the error: %s" % [t for t in state["raw"] if t.startswith("KEY")])
    check("OPEN IN REPLAY EDITOR" not in state["text"] and rd8(MODE) == 0, "duplicate keys: the menu does not open")
    for _ in range(3): frame()
    for vk in (0x73, 0x74, 0x75, 0x76, 0x77, 0x78, 0x79, 0x7A, 0x7B):
        KEYMAP.clear(); frame([vk]); frame()
    check("OPEN IN REPLAY EDITOR" not in state["text"] and rd8(MODE) == 0 and status_line() is None,
          "duplicate keys: no F4-F12 key opens anything")
    print("RESULT:", "PASS" if not fails else "FAIL %d" % len(fails))
    sys.exit(1 if fails else 0)
if KEYBACK:
    frame([0x75]); frame()
    check("OPEN IN REPLAY EDITOR" in state["text"] and any(t.endswith(INI_KEYS["MENU"] + " CLOSE") for t in state["raw"]),
          "custom MENU key %s opens the menu, footer names it" % INI_KEYS["MENU"])
    frame([0x75]); frame()
    for _ in range(3): frame()
print("frames in file:", NFR)
frame(); frame()
check(rd8(MODE) == 0 and status_line() is None, "idle: recording, no editor HUD")
check(state["ini_path"] == "D:\\Games\\GTA San Andreas\\CLEO\\ReplayEditor.ini", "INI path next to the game: %s" % state["ini_path"])
frame([0x75]); frame()
check(rd8(MODE) == 0 and "OPEN IN REPLAY EDITOR" in state["text"] and "PLAY REPLAY" in state["text"], "F6 opens the menu")
check(abs(max(state["scales"]) - 1920 / 640 * 0.5 * 1.0 * 0.5) < 1e-4, "FONT_SCALE default 50%%: largest text x-scale %.3f" % max(state["scales"]))
def keystate_dirty():
    return any(uc.mem_read(0xB73190, 0x270)) or any(uc.mem_read(0xB72CB0, 0x270))
uc.mem_write(0xB73190 + 0x100, b"\xff\x00"); uc.mem_write(0xB72CB0 + 0x100, b"\xff\x00")   # Enter held in the game
frame([0x0D])
check(not keystate_dirty() and "OPEN IN REPLAY EDITOR - SELECT A FILE" in state["text"],
      "menu Enter is hidden from the game (key states cleared)")
frame([0x08]); frame()
uc.mem_write(0xB73190 + 0x100, b"\xff\x00")
frame([0x75])
check("OPEN IN REPLAY EDITOR" not in state["text"] and not keystate_dirty(), "F6 closes the menu (closing frame cleared too)")
uc.mem_write(0xB73190 + 0x100, b"\xff\x00"); frame([0x75])
check(not keystate_dirty(), "keys still hidden while the menu key is held after closing")
uc.mem_write(0xB73190 + 0x100, b"\xff\x00"); frame(); frame()
check(keystate_dirty(), "after releasing, the game gets its keys back")
uc.mem_write(0xB73190, bytes(0x270))
names = open_from_menu(0, "replay.rep")
check(names == ["replay.rep", "old.rep"], "list: .rep/.prj only, newest first: %s" % names)
check(rd8(MODE) == 1 and loaded_by("replay.rep"), "OPEN -> replay.rep loads it into the editor (%s)" % ("window" if LONG else "game loader"))
check(rd32(0x46039C) == 0x859C60, "load operand restored after loading")
check(toast_with("NEW PROJECT - replay.rep"), "toast: new project")
SKIP = bytes.fromhex("83c4089090")
check(state.get("fade_at_trigger") == [SKIP, SKIP] and fade_bytes() == FADE_ORIG,
      "no fade-in: the camera fade calls are skipped for our trigger, restored after (stock F1/F3 keep it)")
check(shown() == 0 and "PAUSED" in status_line(), "starts paused on frame 0: %s" % status_line())
for _ in range(10): frame()
check(shown() == 0, "stays paused")
if not LONG:                                               # paused: the frame on screen is played again (vehicles stay put)
    FRSTART = [(fr[0][1], fr[0][2]) for fr in pframes(rep_bufs)]
    for _ in range(3): frame([0x27]); frame()
    state["interp_at"] = None; frame()
    PLAYERS = set(r[1] for fr in pframes(rep_bufs) for t, _b, _o, r in fr if t == 3 and r[4] == 0)
    want = [raw for t, _b, _o, raw in list(pframes(rep_bufs))[shown()]
            if not (t in (3, 4, 19) and (t == 19 or raw[1] in PLAYERS))]
    got, q = [], state.get("interp_buf") or b""
    while q and q[0] in SIZES:
        got.append(q[:SIZES[q[0]]]); q = q[SIZES[q[0]]:]
        if got[-1][0] == 8: break
    check(state["interp_at"] and state["interp_at"][2] == 1.0 and got == want and PLAYERS,
          "paused: frame %d is played again every frame, without the player's packets (players %s, %d packets)" % (shown(), sorted(PLAYERS), len(got)))
    for _ in range(3): frame([0x25]); frame()
# paused, no time keys: the game's clock must not run on (CClock::Update keeps advancing it)
def rec_clock(fr):
    c = [raw for t, _b, _o, raw in list(pframes(rep_bufs))[fr] if t == 6][0]
    return c[1], c[2]
uc.mem_write(0xB70153, bytes([3])); uc.mem_write(0xB70152, bytes([33]))     # as if the clock ran on
frame()
check((rd8(0xB70153), rd8(0xB70152)) == rec_clock(0) and rd8(0xB70150) == 0,
      "paused without time keys: clock pinned to the recorded %02d:%02d" % rec_clock(0))
frame([0x27]); frame()
uc.mem_write(0xB70152, bytes([59])); frame()
check((rd8(0xB70153), rd8(0xB70152)) == rec_clock(1), "after stepping: clock = recorded clock of frame 1")
frame([0x25]); frame()
for _ in range(5): frame([0x27]); frame()
check(shown() == 5, "Right x5 -> frame 5 (%s)" % shown())
frame([0x10, 0x27]); frame([0x10])
check(shown() == 35, "Shift+Right -> frame 35 (%s)" % shown())
frame([0x25]); frame()
check(shown() == 34, "Left -> 34 (%s)" % shown())
frame([0x10, 0x25]); frame([0x10])
check(shown() == 4, "Shift+Left -> 4 (%s)" % shown())
frame([0x23]); frame()
check(shown() == NFR - 1, "End -> last frame (%s)" % shown())
for _ in range(30): frame()
check(rd8(MODE) == 1 and not state["finished"], "paused at end does not finish playback")
frame([0x20]); frame()
check(shown() <= 2 and "PLAYING" in status_line(), "Space at end restarts from 0 (%s after 2 frames)" % shown())
for _ in range(100): frame()
if SMOOTH:
    want = ct_index(CT[0] + 33 * 101)
    check(abs(shown() - want) <= 2, "SMOOTH 1x: 101 game frames of 33 ms = frame %d of the recorded time (%s)" % (want, shown()))
else:
    check(abs(shown() - 101) <= 1, "1x plays one frame per game frame (%s)" % shown())
# every frame, in order, exactly once at 1x from the start to the end
if "PLAYING" in status_line(): frame([0x20]); frame()
frame([0x33]); frame(); frame([0x24]); frame()
state["timers"] = []
frame([0x20])
for _ in range((int((CT[-1] - CT[0]) / 33) + 40) if SMOOTH else NFR + 20): frame()
seq = [t for i, t in enumerate(state["timers"]) if i == 0 or t != state["timers"][i - 1]]
src_times = [struct.unpack_from("<I", raw, 4)[0] for f in pframes(rep_bufs) for t, _b, _o, raw in f if t == 9]
check(len(seq) >= NFR - 3 and seq == src_times[NFR - len(seq):],
      "1x play-through processes every source frame once, in order (%d of %d)" % (len(seq), len(src_times)))
check(rd8(MODE) == 1 and not state["finished"], "play-through to the end never finishes the playback")
if SMOOTH:                                                   # one game frame of 33 ms from a frame: full frames, then the share
    frame([0x20]); frame()
    k0 = 40; seek_to = k0
    frame([0x24]); frame()
    while shown() < k0: frame([0x27]); frame()
    state["interp_at"] = None
    frame([0x20])
    i1 = ct_index(CT[k0] + 33)
    u1 = (CT[k0] + 33 - CT[i1]) / (CT[i1 + 1] - CT[i1])
    ia = state.get("interp_at")
    check(shown() == i1 and ia and abs(ia[2] - u1) < 0.01,
          "SMOOTH: 33 ms after frame %d the clock shows frame %d + %.2f (blend %s)" % (k0, i1, u1, ia and round(ia[2], 3)))
    frame()
    ia2 = state.get("interp_at")
    i2 = ct_index(CT[k0] + 66); u2 = (CT[k0] + 66 - CT[i2]) / (CT[i2 + 1] - CT[i2])
    b2 = u2 if i2 != i1 else (u2 - u1) / (1 - u1)
    check(shown() == i2 and ia2 and abs(ia2[2] - b2) < 0.01,
          "SMOOTH: next game frame: frame %d + %.2f (blend of the rest %.3f, got %s)" % (i2, u2, b2, ia2 and round(ia2[2], 3)))
    frame([0x20]); frame(); frame([0x23]); frame()          # paused at the end again, as before
frame([0x35]); frame()
s0 = shown()
for _ in range(50): frame()
w4 = ct_index(CT[s0] + 50 * 33 * 4) - s0 if SMOOTH else 200
check(abs(shown() - s0 - w4) <= 4 or (s0 + w4 >= NFR - 1 and shown() >= NFR - 2), "4x speed (%d -> %d)" % (s0, shown()))
frame([0x31]); frame()
s0 = shown()
for _ in range(40): frame()
w1 = ct_index(CT[s0] + 40 * 33 * 0.25) - s0 if SMOOTH else 10
check(abs(shown() - s0 - w1) <= 1 or s0 >= NFR - 2, "0.25x speed (%d -> %d)" % (s0, shown()))
frame([0x33])
for _ in range(NFR * 4): frame()
check(rd8(MODE) == 1 and not state["finished"] and "PAUSED" in status_line(),
      "1x to the end: auto-pause, never finishes (%s)" % shown())
frame([0x24]); frame()
check(shown() == 0, "Home -> 0 (%s)" % shown())
frame([0x31]); frame([0x20])
for _ in range(NFR * 5): frame()
check(rd8(MODE) == 1 and not state["finished"], "0.25x to the end never finishes (%s)" % shown())
# cross every buffer boundary backwards one frame at a time near boundaries
frame([0x33]); frame([0x23]); frame()
ok = True
for _ in range(NFR - 1):
    before = shown(); frame([0x25]); frame()
    if shown() != before - 1:
        ok = False; print("    left from", before, "->", shown()); break
check(ok, "Left from the last frame back to 0, one by one, across buffer boundaries")
# keys pressed in the editor pile up in the pad's PCTemp*State while CPad::Update is skipped
uc.mem_write(pad_area + 0x78 + 0x24, b"\xff\x00")       # e.g. C (crouch) pressed in the editor
uc.mem_write(pad_area + 0xD8, b"\x05\x00")
frame([ord('C')])
check(not any(uc.mem_read(pad_area + 0x78, 0x90)), "editor: key presses for the game are dropped every frame")
uc.mem_write(pad_area + 0x78 + 0x24, b"\xff\x00")
exit_ed()
check(rd8(MODE) == 0 and status_line() is None, "F6 exits: playback finished by the editor, HUD gone")
check(not any(uc.mem_read(pad_area, 0x60)) and not any(uc.mem_read(pad_area + 0x78, 0x90)),
      "exit: pad input cleared, nothing pressed in the editor reaches the game")
check(not state["finished"], "game never hit end-of-data on its own")
# ---------------- phase 3: free camera + keyframes ------------------------
import math
def fset(a, v): uc.mem_write(a, struct.pack("<f", v))
def fget(a): return struct.unpack("<f", bytes(uc.mem_read(a, 4)))[0]
def campos(): return [fget(0xB6F9CC + 4 * k) for k in range(3)]
def camfwd(): return [fget(0xB6F9AC + 4 * k) for k in range(3)]
def rwpos(): return [fget(RWFRAME + 0x10 + 0x30 + 4 * k) for k in range(3)]
def hudline(prefix):
    for t in state["text"]:
        if t.startswith(("PAUSED", "PLAYING")): continue
        if t.startswith(prefix) or (prefix == "KEYFRAMES" and "KEYFRAMES " in t): return t
    return ""
def player(f):
    fr = list(pframes(rep_bufs))[f]
    g = [raw for t, _b, _o, raw in fr if t == 5][0]
    return struct.unpack_from("<3f", g, 0x4C)
# a plausible recorded camera so pose_from_camera has something to read
for k, v in enumerate((0, 1, 0)): fset(0xB6F99C + 4 * k, v)       # right
for k, v in enumerate((1, 0, 0)): fset(0xB6F9AC + 4 * k, v)       # fwd
for k, v in enumerate((0, 0, 1)): fset(0xB6F9BC + 4 * k, v)       # up
for k, v in enumerate((100, 200, 30)): fset(0xB6F9CC + 4 * k, v)  # pos
fset(0x8D5038, 70.0)
open_from_menu(0, "replay.rep")
check(rd8(MODE) == 1 and "CAM RECORDED" in (status_line() or ""), "re-enter, recorded camera: %s" % (status_line() or ""))
check(not any(t.startswith("PLAYBACK") for t in state["text"]) and "H SHOW HELP" in state["text"], "help closed by default")
frame([ord('H')]); frame()
check(any(t.startswith("PLAYBACK") for t in state["text"]), "H shows help")
check(not any("WORK ON IT" in t or "IS KEPT" in t for t in state["text"]) and any(t.startswith("TRACKS") for t in state["text"])
      and any(t.startswith("SAVE") and "F7: SAVE PROJECT:  " in t and t.endswith(".edit. DATE-TIME .prj") for t in state["text"])
      and any("F8: SAVE AS NEW PROJECT:  replay.edit. DATE-TIME .prj" in t for t in state["text"])
      and not any("<" in t or ">" in t for t in state["text"]),
      "help: shortened TRACKS lines, SAVE = F7: SAVE PROJECT -> <base>.edit.<DATE-TIME>.prj")
def glyph_boxes(prefix):
    """printed lines starting with prefix: [(x, text, boxes drawn after it)]"""
    out = []
    for k, (px, t, r0, _) in enumerate(state["prints"]):
        if not t.startswith(prefix): continue
        r1 = state["prints"][k + 1][2] if k + 1 < len(state["prints"]) else len(state["rects"])
        out.append((px, t, state["rects"][r0:r1], state["prints"][k][3]))
    return out
gb = glyph_boxes("KEYFRAMES")
ok = len(gb) == 1
if ok:
    px, t, rs, fsx = gb[0]; i0 = t.index("D    ") + 5
    lefts = set(round(r[0][0], 2) for r in rs)
    exp = [round(px + 10.0 * i0 * fsx + 2.0 * fsx, 2), round(px + 10.0 * (i0 + 4) * fsx + 4.0 * fsx, 2), round(px + 10.0 * (i0 + 4) * fsx + 8.5 * fsx, 2)]
    ok = ("[" not in t and "]" not in t and len(rs) == 6 and all(c == bytes((225, 225, 225, 255)) for _, c in rs)
          and all(e in lefts for e in exp) and t[:i0] in state["widths"] and t[:i0 + 4] in state["widths"])
check(ok, "help '[ / ]': printed as spaces, 3 + 3 boxes in the text colour at the measured places %s" % ([(r[0][0], r[0][1]) for r in gb[0][2]] if gb else None))
gb = [g for g in glyph_boxes("") if "DATE-TIME" in g[1]]
check(len(gb) == 2 and all(len(g[2]) == 6 for g in gb), "help F7 / F8 lines: [DATE-TIME] -> 2 brackets drawn each %s" % [len(g[2]) for g in gb])
check(glyph_boxes("PLAYBACK") and not glyph_boxes("PLAYBACK")[0][2], "a line without missing letters draws no boxes")
frame([ord('H')]); frame()
check(not any(t.startswith("PLAYBACK") for t in state["text"]), "H hides it again")
frame([0x09]); frame()
check("CAM FREE" in (status_line() or ""), "Tab -> free camera")
p0 = campos()
check(max(abs(a - b) for a, b in zip(p0, (100, 200, 30))) < 1e-3, "free cam starts at current camera %s" % p0)
for _ in range(30): frame([ord('W')])
p1 = campos()
check(abs(p1[0] - 100 - 12.0 * 30 * 0.033) < 0.6 and abs(p1[1] - 200) < 1e-2, "W moves forward ~12 m/s: %s" % p1)
check(max(abs(a - b) for a, b in zip(rwpos(), p1)) < 1e-4, "RW frame matrix follows TheCamera")
fset(0xB73424, 20.0)
frame(); fset(0xB73424, 0.0); frame()
fw = camfwd()
check(abs(math.atan2(fw[1], fw[0]) - (-0.1)) < 1e-3, "mouse X turns yaw like the look-around cam (yaw %.3f)" % math.atan2(fw[1], fw[0]))
frame([ord('K')]); frame()
check("KEYFRAMES 1" in hudline("KEYFRAMES"), "K adds keyframe at frame 1: %s" % hudline("KEYFRAMES"))
kp0, kf0 = campos(), camfwd()
for _ in range(2): frame([0x10, 0x27]); frame([0x10])
check(shown() == 60, "Shift+Right x2 -> 60 (%s)" % shown())
for _ in range(20): frame([ord('D')])
frame([ord('K')]); frame()
kp1 = campos()
check("KEYFRAMES 2" in hudline("KEYFRAMES"), "second keyframe at 60")
frame([0x09]); frame([0x24]); frame()
check("CAM KEYFRAMES" in (status_line() or "") and max(abs(a - b) for a, b in zip(campos(), kp0)) < 1e-3,
      "frame 0 shows keyframe 1 pose (%s)" % campos())
hl = hudline("KEYFRAMES") or ""
check(hl.endswith("ON KEYFRAME") and [sum(c == bytes((210, 210, 210, 255)) for _, c in g[2]) for g in glyph_boxes("START")] == [6],
      "on a keyframe, free camera off: the line ends without a space (CFont shows nothing then), brackets drawn: %r" % hl[-20:])
for _ in range(2): frame([0x10, 0x27]); frame([0x10])
check(max(abs(a - b) for a, b in zip(campos(), kp1)) < 1e-3, "frame 60 shows keyframe 2 pose")
frame([0x24]); frame()
for _ in range(30): frame([0x27]); frame()
mid = campos()
check(min(kp0[i], kp1[i]) - 0.01 <= mid[i] <= max(kp0[i], kp1[i]) + 0.01 for i in range(3)) if False else None
check(all(min(kp0[i], kp1[i]) - 0.01 <= mid[i] <= max(kp0[i], kp1[i]) + 0.01 for i in range(3))
      and mid != kp0 and mid != kp1, "frame 30 interpolates between keys %s" % mid)
frame([0x21]); frame()
check("SELECTED 1" in hudline("KEYFRAMES") and shown() == 0, "PgUp selects keyframe 1 and seeks (%s)" % shown())
# Tab must start the free camera from the camera on screen, not the last free pose
for _ in range(30): frame([0x27]); frame()
onscreen = campos()
frame([0x09]); frame()
check("CAM FREE" in (status_line() or "") and max(abs(a - b) for a, b in zip(campos(), onscreen)) < 1e-3,
      "Tab again starts from the on-screen (keyframe path) camera %s" % campos())
frame([0x09]); frame([0x21]); frame()

frame([0x10, ord('B')]); frame([0x10])
check(toast_with("KEYFRAME 1: CUT"), "Shift+B from SMOOTH -> CUT (reverse order)")
for _ in range(30): frame([0x27]); frame()
check(max(abs(a - b) for a, b in zip(campos(), kp0)) < 1e-3, "B (cut) holds keyframe 1 until keyframe 2")
# interpolation types between two keys (0 and 60): progress at frame 15 (u = 0.25)
def frac15():
    frame([0x21]); frame()
    for _ in range(15): frame([0x27]); frame()
    d = [b - a for a, b in zip(kp0, kp1)]
    q = [c - a for a, c in zip(kp0, campos())]
    return sum(x * y for x, y in zip(q, d)) / sum(x * x for x in d)
def cat(u): return 0.5 * (u + 3 * u * u - 2 * u ** 3)   # spline with the end keys doubled
U15 = seg_u(15, 0, 60)                                     # by time (SMOOTH) / 0.25
EXPECT = [("SMOOTH", cat(U15)), ("AUTO", U15 + U15 ** 2 - U15 ** 3), ("LINEAR", U15), ("EASE IN", cat(U15 ** 2)), ("EASE OUT", cat(1 - (1 - U15) ** 2)),
          ("EASE IN-OUT", cat(U15 * U15 * (3 - 2 * U15))), ("CONSTANT SPEED", U15), ("CUSTOM", U15)]   # CUSTOM: straight = by distance
frame([0x21]); frame([ord('B')]); frame()
for name, want in EXPECT:
    got = frac15()
    check(name in hudline("KEYFRAMES") and abs(got - want) < 0.01,
          "interp %s: progress at u=%.3f is %.3f (want %.3f) [%s]" % (name, U15, got, want, hudline("KEYFRAMES")[-40:]))
    frame([0x21]); frame([ord('B')]); frame()
check("CUT" in hudline("KEYFRAMES"), "B after CUSTOM -> CUT (wraps): %s" % hudline("KEYFRAMES")[-30:])
frame([0x21]); frame([ord('T')]); frame()
order = [hudline("KEYFRAMES")]
frame([ord('T')]); frame(); order.append(hudline("KEYFRAMES"))
# FOLLOW (cut): position = player + recorded offset, direction = the keyframe's own (not at the player)
for _ in range(10): frame([0x27]); frame()
fw, pc, pl, p0 = camfwd(), campos(), player(shown()), player(0)
check(max(abs(pc[k] - (pl[k] + kp0[k] - p0[k])) for k in range(3)) < 1e-2, "FOLLOW keeps the offset to the player")
check(sum(a * b for a, b in zip(fw, kf0)) > 0.9999, "FOLLOW keeps the keyframe's own direction (independent of the player)")
d = [pl[0] - pc[0], pl[1] - pc[1], pl[2] + 0.6 - pc[2]]
n = math.sqrt(sum(x * x for x in d)); d = [x / n for x in d]
check(sum(a * b for a, b in zip(fw, d)) < 0.999, "FOLLOW does not turn toward the player")
frame([0x24]); frame()
frame([ord('T')]); frame(); order.append(hudline("KEYFRAMES"))
check("RECORDED CAMERA" in order[0] and "FOLLOW PLAYER" in order[1] and "LOOK AT PLAYER" in order[2],
      "T order from FREE: RECORDED -> FOLLOW -> LOOK AT PLAYER")
check("LOOK AT PLAYER" in hudline("KEYFRAMES"), "T -> LOOK AT PLAYER: %s" % hudline("KEYFRAMES"))
for _ in range(10): frame([0x27]); frame()
fw, pc, pl = camfwd(), campos(), player(shown())
d = [pl[0] - pc[0], pl[1] - pc[1], pl[2] + 0.6 - pc[2]]
n = math.sqrt(sum(x * x for x in d)); d = [x / n for x in d]
check(sum(a * b for a, b in zip(fw, d)) > 0.999, "LOOK AT aims at the recorded player")
# FOLLOW & LOOK AT PLAYER (the old FOLLOW): offset to the player kept + aims at the player
frame([ord('T')]); frame()
check("FOLLOW & LOOK AT PLAYER" in hudline("KEYFRAMES"), "T after LOOK AT -> FOLLOW & LOOK AT PLAYER: %s" % hudline("KEYFRAMES"))
fw, pc, pl, p0 = camfwd(), campos(), player(shown()), player(0)
check(max(abs(pc[k] - (pl[k] + kp0[k] - p0[k])) for k in range(3)) < 1e-2, "FOLLOW & LOOK keeps the offset to the player")
d = [pl[0] - pc[0], pl[1] - pc[1], pl[2] + 0.6 - pc[2]]
n = math.sqrt(sum(x * x for x in d)); d = [x / n for x in d]
check(sum(a * b for a, b in zip(fw, d)) > 0.999, "FOLLOW & LOOK aims at the player")
frame([ord('T')]); frame()
check(hudline("KEYFRAMES").endswith("FREE") or "  FREE" in hudline("KEYFRAMES"), "then T -> FREE: %s" % hudline("KEYFRAMES"))
frame([ord('T')]); frame()
check("RECORDED CAMERA" in hudline("KEYFRAMES"), "then T -> RECORDED CAMERA (full cycle of 5)")
frame([ord('T')]); frame(); frame([ord('T')]); frame()
check("LOOK AT PLAYER" in hudline("KEYFRAMES") and "FOLLOW &" not in hudline("KEYFRAMES"), "back to LOOK AT PLAYER")
# K: new keyframe inherits the previous keyframe's type; toast feedback
frame([0x09]); frame()                       # free cam on
for _ in range(10): frame([0x27]); frame()   # frame 20: between key 1 (LOOK) and key 2
frame([ord('K')])
toast = [t for t in state["text"] if t.startswith("KEYFRAME ") and ("ADDED" in t or "UPDATED" in t)]
k1type = "LOOK AT PLAYER" if "LOOK" in hudline("KEYFRAMES") else ""
check(toast and "ADDED" in toast[0], "K shows an ADDED toast: %s" % toast)
check(toast and toast[0].endswith("LOOK AT PLAYER"), "new keyframe inherits previous type (LOOK AT PLAYER): %s" % toast)
frame(); frame([ord('K')])
toast = [t for t in state["text"] if t.startswith("KEYFRAME ")]
check(toast and "UPDATED" in toast[0], "K again on the same frame shows UPDATED: %s" % toast)
for _ in range(12): frame()
check(bool([t for t in state["text"] if t.startswith("KEYFRAME ")]), "toast still visible after 0.4 s")
for _ in range(5): frame()
check(not [t for t in state["text"] if t.startswith("KEYFRAME ")], "toast gone after 0.56 s")
frame([0x2E]); frame(); frame([0x09]); frame()
frame([0x21]); frame(); frame([ord('T')]); frame(); frame([ord('T')]); frame(); frame([ord('T')]); frame()
check("RECORDED CAMERA" in hudline("KEYFRAMES"), "T x3 more (FOLLOW & LOOK, FREE) -> RECORDED")
look_before = state.get("look", 0)
for _ in range(5): frame([0x27]); frame()
check(state.get("look", 0) > look_before and "CAM RECORDED" in (status_line() or ""), "RECORDED segment uses the game camera")
frame([0x22]); frame([0x2E]); frame()
check("KEYFRAMES 1" in hudline("KEYFRAMES"), "PgDn + Del deletes keyframe 2")
frame([ord('P')]); frame()
check("PLAYING" in (status_line() or "") and shown() <= 2, "P previews from the start")
for _ in range(NFR + 50): frame()
check(rd8(MODE) == 1 and not state["finished"], "preview runs to the end without finishing")
exit_ed()
check(rd8(MODE) == 1 and toast_with("UNSAVED CHANGES"), "F6 with unsaved changes asks first: %s" % toast_with("UNSAVED"))
exit_ed()
check(rd8(MODE) == 0 and abs(fget(0x8D5038) - 70.0) < 1e-4, "second F6 exits, FOV 70 restored")
# ---------------- phase 4: trim, save, project -----------------------------
import tempfile
from reptrim import validate
open_from_menu(0, "replay.rep")
check(rd8(MODE) == 1 and "KEYFRAMES 0" in hudline("START"), "a .rep always opens as a new project: %s" % hudline("START"))
frame([0x10, 0x27]); frame([0x10])
check(shown() == 30, "at frame 30 (%s)" % shown())
frame([ord('I')])
check(toast_with("START - FRAME 31"), "I sets the start mark: %s" % toast_with("START"))
frame()
for _ in range(5): frame([0x10, 0x27]); frame([0x10])
for _ in range(20): frame([0x27]); frame()
check(shown() == 200, "at frame 200 (%s)" % shown())
frame([ord('O')])
check(toast_with("END - FRAME 201"), "O sets the end mark: %s" % toast_with("END"))
frame([0x24]); frame()
check(shown() == 30, "Home -> start mark (%s)" % shown())
frame([0x23]); frame()
check(shown() == 200, "End -> end mark (%s)" % shown())
# keyframes at 50 and 150 with the free camera
frame([0x24]); frame()
for _ in range(20): frame([0x27]); frame()
frame([0x09]); frame()
for _ in range(10): frame([ord('W')])
frame([ord('K')]); frame()
keyA = campos()
for _ in range(100): frame([0x27]); frame()
for _ in range(15): frame([ord('D')])
frame([ord('K')]); frame()
keyB = campos()
frame([0x09]); frame()
check("KEYFRAMES 2" in hudline("START") and shown() == 150, "keyframes at 50 and 150")
frame([0x09]); frame()
check("CAM FREE" in status_line(), "free camera on again")
frame([0x20]); frame()
check("PLAYING" in status_line() and "CAM FREE" not in status_line(), "Space plays with the free camera turned off: %s" % status_line())
frame([0x20]); frame()
frame([0x09]); frame(); frame([ord('P')]); frame()
check("PLAYING" in status_line() and "CAM FREE" not in status_line(), "P previews with the free camera turned off")
frame([0x20]); frame(); frame([0x23]); frame(); frame([0x24]); frame()
# ---------------- weather / time tracks ---------------------------------------
W_OLD, W_NEW, W_U, C_H, C_M, C_S = 0xC81320, 0xC8131C, 0xC8130C, 0xB70153, 0xB70152, 0xB70150
def rd16(a): return struct.unpack("<h", bytes(uc.mem_read(a, 2)))[0]
def wr16(a, v): uc.mem_write(a, struct.pack("<h", v))
def goto(fr):
    while shown() < fr: frame([0x27]); frame()
    while shown() > fr: frame([0x25]); frame()
wr16(W_OLD, 0); wr16(W_NEW, 0); fset(W_U, 0.0); wr8(C_H, 12); wr8(C_M, 0); wr16(C_S, 0)
frame([0x28]); frame()
check("WEATHER KEYS 0" in hudline("START"), "Down selects the weather track: %s" % hudline("START"))
goto(60)
frame([ord('K')])
check(toast_with("WEATHER KEY 1 ADDED - FRAME 61 - EXTRA SUNNY LA"), "K adds a weather key with the current weather: %s" % toast_with("WEATHER"))
frame(); frame([ord('T')]); frame(); frame([ord('T')])
check(toast_with("WEATHER KEY 1 - FRAME 61 - EXTRA SUNNY SMOG LA"), "T cycles the weather type: %s" % toast_with("WEATHER"))
frame()
check(rd16(W_OLD) == 2 and rd16(W_NEW) == 2, "weather applied at the key (type 2)")
goto(120)
frame([ord('K')]); frame(); frame([0xBE])
check(toast_with("WEATHER KEY 2 - FRAME 121 - SUNNY SMOG LA"), "K at 120 + '.' -> SUNNY SMOG LA: %s" % toast_with("WEATHER"))
frame()
check(rd16(W_OLD) == 3 and rd16(W_NEW) == 3, "after the last key the weather holds type 3")
# [ / ]: move the selected key one frame
frame([0xDB])
check(toast_with("WEATHER KEY 2 MOVED TO FRAME 120") and shown() == 119, "[ moves the selected key one frame back and follows it (%s)" % shown())
frame(); frame([0xDD])
check(toast_with("WEATHER KEY 2 MOVED TO FRAME 121") and shown() == 120, "] moves it forward again")
frame(); goto(121); frame([ord('K')]); frame()
frame([0x21]); frame()
check("SELECTED 2: FRAME 121" in hudline("START"), "PgUp selects key 2 again")
frame([0xDD])
check(toast_with("CANNOT MOVE - FRAME 122 ALREADY HAS A KEYFRAME"), "blocked by the next key: %s" % toast_with("CANNOT"))
check("SELECTED 2: FRAME 121" in hudline("START"), "the blocked key did not move")
for _ in range(12): frame()
check(toast_with("CANNOT MOVE"), "message still visible after 0.4 s")
for _ in range(5): frame()
check(not toast_with("CANNOT MOVE"), "message gone after 0.56 s")
frame([0x22]); frame(); frame([0x2E]); frame()
check("WEATHER KEYS 2" in hudline("START"), "helper key removed again")
goto(120)
goto(90)
_u = seg_u(90, 60, 120); _wu = _u * _u * (3 - 2 * _u)          # SMOOTH weather = ease in-out of the time share
check(rd16(W_OLD) == 2 and rd16(W_NEW) == 3 and abs(fget(W_U) - _wu) < 0.02, "SMOOTH: type 2 -> 3 blend %.3f at frame 90 (%.3f)" % (_wu, fget(W_U)))
check("SUNNY SMOG LA" in status_line(), "status line shows the weather: %s" % status_line())
goto(40)
wr16(W_OLD, 1); wr16(W_NEW, 1); frame()
check(rd16(W_OLD) == 1, "before the first weather key the recorded weather is kept")
# time track
frame([0x28]); frame()
check("TIME KEYS 0" in hudline("START"), "Down again selects the time track")
goto(60)
frame([ord('K')])
_h, _m = rec_clock(60); B = _h * 60 + _m                # the clock is the recorded one here
def hm(m): m %= 1440; return "%02d:%02d" % (m // 60, m % 60)
def clk(): return rd8(C_H) * 60 + rd8(C_M)
check(toast_with("TIME KEY 1 ADDED - FRAME 61 - " + hm(B)), "K adds a time key with the current (recorded) clock: %s" % toast_with("TIME"))
frame(); frame([0x10, 0xBE]); frame([0x10])
check(toast_with("TIME KEY 1 - FRAME 61 - " + hm(B + 60)), "Shift+'.' -> +1 hour: %s" % toast_with("TIME"))
goto(120)
frame([ord('K')]); frame()
for _ in range(10): frame([0x10, 0xBE]); frame([0x10])
frame([0xBC]); frame()
check("SELECTED 2: FRAME 121  " + hm(B + 650) in hudline("START"), "key 2 = key 1 + 10 h - 10 min = %s: %s" % (hm(B + 650), hudline("START")))
goto(90)
U90 = seg_u(90, 60, 120)
W90 = B + 60 + int(590 * U90)
check(abs(clk() - W90 % 1440) <= 1, "LINEAR time lapse: %s -> %s, frame 90 (u %.3f) = %s (%s)" % (hm(B + 60), hm(B + 650), U90, hm(W90), hm(clk())))
check("LINEAR" in hudline("START"), "time key shows LINEAR (the old SMOOTH): %s" % hudline("START")[-30:])
for nm, uu in (("EASE IN", U90 ** 2), ("EASE OUT", 1 - (1 - U90) ** 2), ("EASE IN-OUT", U90 * U90 * (3 - 2 * U90))):
    frame([0x21]); frame([ord('B')]); ts = toast_with("TIME KEY 1"); frame(); goto(90)
    want = (B + 60 + int(590 * uu)) % 1440
    check(ts and ts[0].endswith("  " + nm) and abs(clk() - want) <= 1,
          "time %s: frame 90 = %s (want ~%s) %s" % (nm, hm(clk()), hm(want), ts))
frame([0x21]); frame([ord('B')]); frame(); goto(90)
check(abs(clk() - W90 % 1440) <= 1 and "CUSTOM" in hudline("START"), "time CUSTOM (straight): frame 90 = %s (want ~%s)" % (hm(clk()), hm(W90)))
frame([0x21]); frame([ord('B')]); frame(); goto(90)
check(clk() == (B + 60) % 1440 and "CUT" in hudline("START"), "CUT: holds %s until the next key (%s)" % (hm(B + 60), hm(clk())))
frame([0x21]); frame([ord('B')]); frame()
check("LINEAR" in hudline("START"), "B after CUT -> LINEAR (wraps)")
goto(150)
frame([ord('K')]); frame()
for _ in range(4): frame([0x10, 0xBE]); frame([0x10])
check("SELECTED 3: FRAME 151  " + hm(B + 890) in hudline("START"), "key 3 = key 2 + 4 h: %s" % hudline("START"))
goto(135)
W135 = B + 650 + int(240 * seg_u(135, 120, 150))
check(abs(clk() - W135 % 1440) <= 1, "time runs forward (across midnight when needed): %s -> %s, frame 135 = %s (%s)" % (hm(B + 650), hm(B + 890), hm(W135), hm(clk())))
frame([0x2E]); frame()
check("TIME KEYS 2" in hudline("START"), "Del removes the selected time key")
frame([0x26]); frame(); frame([0x26]); frame()
check("KEYFRAMES 2" in hudline("START"), "Up, Up -> back on the camera track: %s" % hudline("START"))
frame([0xDD])
check(toast_with("KEYFRAME 2 MOVED TO FRAME 152") and "SELECTED 2: FRAME 152" in hudline("START"), "] moves the selected camera key: %s" % toast_with("KEYFRAME"))
frame(); frame([0xDB]); frame()
check("SELECTED 2: FRAME 151" in hudline("START"), "[ moves it back")
frame([0x24]); frame()
frame([ord('P')]); frame()
for _ in range(400): frame()
check(shown() == 200 and "PAUSED" in status_line() and rd8(MODE) == 1, "preview plays start->end mark and stops (%s)" % shown())
state["lt"] = 0
P1, P2, P3 = ("replay.edit.2026NOV17-1530%02d.prj" % i for i in range(3))
def newest_prj():
    return max((k for k in FS if k[0] == "docs" and k[1].endswith(".prj")), key=lambda k: FTIME.get(k, 0))[1]
frame([0x76])
check(toast_with("SAVED " + P1 + " - 2 KEYFRAMES, 171 FRAMES"), "F7 saves the project with the date and time in its name: %s" % toast_with("SAVED"))
frame()
check(("docs", "replay.edit.rep") not in FS and ("docs", "replay.edit.prj") not in FS, "F7 writes no replay.edit.rep / undated .prj")
check(("docs", P1) in FS, P1 + " written in the user folder")
src_bytes = bytes(FS[("docs", "replay.rep")])
pj = bytes(FS[("docs", P1)])
ENV = 4 + 8 * 2 + 4 + 8 * 2          # weather keys (2) + time keys (2), 8 bytes each
MUS_TAIL = 272                                           # v7: music (u32 on, name 260, start, volume)
CV0 = 4                                                  # v8: CUSTOM curves (u32 n = 0 here + n x 16)
def clo_tail(n): return 4 + 384 * n + MUS_TAIL + CV0          # v6: u32 n + n x (on, CLOTHES 120, name 260); v7 + music; v8 + curves
CT1 = clo_tail(1)
check(struct.unpack_from("<I", pj, 4)[0] == 9 and len(pj) == 292 + 52 * 2 + ENV + 4 + len(src_bytes) + 4 + CT1
      and pj[292 + 104 + ENV + 4:-4 - CT1] == src_bytes and pj[-4 - CT1:-CT1] == bytes(4)
      and pj[-CT1:] == struct.pack("<I", 1) + bytes(384) + bytes(MUS_TAIL) + bytes(CV0),
      "project v9: keys + weather/time keys + the source replay byte for byte + no sub (%d bytes)" % len(pj))
PRJ_IN, PRJ_OUT = struct.unpack_from("<ii", pj, 20)
KEY_T = [struct.unpack_from("<i", pj, 292 + 52 * k)[0] for k in range(2)]
check(25 * 33 <= PRJ_IN <= 35 * 45 and 0 <= KEY_T[0] < KEY_T[1] and PRJ_OUT > PRJ_IN,
      "v5 stores positions in ms from the main start (in %d ms, out %d ms, keys %s)" % (PRJ_IN, PRJ_OUT, KEY_T))
check(fsstate["cwd"] == "root", "directory restored after saving")
nprj = len([k for k in FS if k[1].endswith(".prj")])
frame([0x76]); frame()
check(toast_with("SAVED " + P1) and bytes(FS[("docs", P1)]) == pj and len([k for k in FS if k[1].endswith(".prj")]) == nprj
      and not [k for k in FS if k[1].endswith(".bak")], "F7 again overwrites " + P1 + " (no new file, no .bak)")
frame([0x77]); frame()
check(toast_with("SAVED " + P2) and bytes(FS[("docs", P2)]) == pj and bytes(FS[("docs", P1)]) == pj,
      "F8 saves as a new file " + P2 + ", the first one is kept")
frame([ord('H')]); frame()
check(any(t.startswith("SAVE") and t.endswith("F7: SAVE PROJECT:  " + P2) for t in state["text"]),
      "help F7 line names the current project after F8")
frame([ord('H')]); frame()
check("UNSAVED" not in (status_line() or ""), "saved -> not marked unsaved")
exit_ed()
check(rd8(MODE) == 0, "F6 exits at once after saving")
names = open_from_menu(0, P2)
check(names[:3] == [P2, P1, "replay.rep"], "newest file listed first: %s" % names)
check(shown() == 30 and "PAUSED" in status_line(), "a trimmed project opens on its start mark (%s)" % shown())
check(loaded_by("ReplayEditor.tmp") and toast_with("PROJECT LOADED - 2 KEYFRAMES - replay.rep"),
      "OPEN .prj loads the replay inside it with 2 keyframes (%s)" % loaded["name"])
check(("docs", "ReplayEditor.tmp") not in FS and fsstate["cwd"] == "root", "temporary replay file deleted")
frame([0x28]); frame()
check("WEATHER KEYS 2" in hudline("START"), "weather keys restored from the project")
frame([0x28]); frame()
check("TIME KEYS 2" in hudline("START"), "time keys restored from the project")
frame([0x26]); frame(); frame([0x26]); frame()
frame([0x24]); frame()
check(shown() == 30, "start mark restored (%s)" % shown())
frame([0x23]); frame()
check(shown() == 200, "end mark restored (%s)" % shown())
frame([0x76]); frame()
check(toast_with("SAVED " + P2), "F7 in an opened project saves back into it (%s)" % toast_with("SAVED"))
frame([0x77]); frame()
check(toast_with("SAVED " + P3) and ("docs", P2) in FS, "F8 in an opened project: new dated file with the same base (%s)" % toast_with("SAVED"))
frame([0x76]); frame()
check(toast_with("SAVED " + P3), "after F8, F7 saves into the new file")
exit_ed()
# PLAY .rep: plain game playback of that file
open_from_menu(1, "replay.rep")
check(rd8(MODE) == 1 and (loaded["name"] == "replay.rep" or LONG) and status_line() is None and rd32(0x46039C) == 0x859C60,
      "PLAY .rep: playback of replay.rep, no editor (%s)" % ("window player" if LONG else "game loader"))
for _ in range(5): frame()
check(state["stdcam"] == 0, "PLAY .rep: the game's live camera stays off (file camera shown)")
uc.mem_write(pad_area + 0x6C, b"\xff\x00"); frame()
check(not any(uc.mem_read(pad_area + 0x78, 0x90)), "PLAY .rep: key presses dropped during playback")
wr8(MODE, 0); uc.mem_write(pad_area + 0x6C, b"\xff\x00"); frame()
check(not any(uc.mem_read(pad_area + 0x78, 0x90)), "PLAY .rep ended by the game: pad input cleared")
# PLAY .prj: source + project applied live, stops at the end mark
open_from_menu(1, P2)
seen, nplay, envseen = [], 0, set()
while rd8(MODE) == 1 and nplay < 400:
    seen.append(campos()); envseen.add((rd16(W_OLD), rd16(W_NEW), rd8(C_H))); nplay += 1; frame()
PLAYN = (int((CT[200] - CT[30]) / 33), 170) if SMOOTH else (170, 170)
def play_len_ok(n): return 0.85 * PLAYN[0] - 12 <= n <= 1.15 * PLAYN[0] + 12 if SMOOTH else 160 <= n <= 180
check(status_line() is None and play_len_ok(nplay) and not state["finished"],
      "PLAY .prj: no HUD, plays start->end mark then returns to the game (%d frames)" % nplay)
check(any(max(abs(a - b) for a, b in zip(c, keyA)) < (0.5 if SMOOTH else 1e-3) for c in seen), "PLAY .prj shows the keyframe camera")
check(not any(c[0] == 9999.0 for c in seen), "PLAY .prj: never overwritten by the game's live camera")
check((3, 3, (B + 650) // 60 % 24) in envseen and any(e[0] == 2 and e[1] == 3 for e in envseen), "PLAY .prj applies the weather and time tracks")
# the project works without its .rep
saved_rep = FS.pop(("docs", "replay.rep"))
for _ in range(100): frame()
names = open_from_menu(0, P2)
check("replay.rep" not in names and rd8(MODE) == 1 and toast_with("PROJECT LOADED - 2 KEYFRAMES"),
      "replay.rep deleted: replay.edit.prj still opens")
frame([0x24]); frame()
check(shown() == 30 and "KEYFRAMES 2" in hudline("START"), "keyframes and start mark restored without the .rep")
frame([0x76]); frame()
check(bytes(FS[("docs", newest_prj())])[292 + 104 + ENV + 4:-4 - CT1] == src_bytes, "saving again keeps the embedded replay")
exit_ed()
open_from_menu(1, P2)
nplay = 0
while rd8(MODE) == 1 and nplay < 400: nplay += 1; frame()
check(play_len_ok(nplay), "PLAY .prj works without the .rep (%d frames)" % nplay)
FS[("docs", "replay.rep")] = saved_rep
# old v2 project (no replay inside) still loads from its .rep
v2 = FS[("docs", P2)]; v2 = bytearray(v2[:292 + 48] + v2[292 + 52:292 + 100])     # keys of 48 bytes
struct.pack_into("<I", v2, 4, 2)
struct.pack_into("<ii", v2, 20, 30, 200)                   # v2: in / out / key positions are frames
struct.pack_into("<i", v2, 292, 0); struct.pack_into("<i", v2, 292 + 48, 60)
FS[("docs", "old.edit.prj")] = v2; touch(("docs", "old.edit.prj"))
open_from_menu(0, "old.edit.prj")
check(rd8(MODE) == 1 and loaded_by("replay.rep") and toast_with("PROJECT LOADED - 2 KEYFRAMES"),
      "old v2 project loads its replay.rep")
exit_ed()
# a project whose replay was re-recorded is refused
pj = FS[("docs", P2)]
struct.pack_into("<I", pj, 8, struct.unpack_from("<I", pj, 8)[0] + 1)
open_from_menu(0, P2)
check(rd8(MODE) == 0 and any("PROJECT DOES NOT MATCH" in t for t in state["text"]), "mismatching project refused")
for _ in range(100): frame()
# not a replay file / truncated file: refused before the game's loader runs
FS[("docs", "bad.rep")] = bytearray(b"hello world, not a replay" * 10); touch(("docs", "bad.rep"))
FS[("docs", "tiny.rep")] = bytearray(b"GtaSA29\0" + bytes(10)); touch(("docs", "tiny.rep"))
nloads = len(state.get("loads", []))
open_from_menu(1, "bad.rep")
check(rd8(MODE) == 0 and any(t.startswith("NOT A SAN ANDREAS REPLAY FILE") for t in state["text"])
      and len(state.get("loads", [])) == nloads, "bad header refused before loading")
for _ in range(100): frame()
open_from_menu(0, "tiny.rep")
check(rd8(MODE) == 0 and any(t.startswith("REPLAY FILE HAS A BAD SIZE") for t in state["text"]), "truncated file refused")
for _ in range(100): frame()
# mission in progress: warning, second Enter loads
wr32(0xA476AC, 0x40); wr32(0xA49960 + 0x40, 1)
frame([0x75]); frame(); frame([0x0D]); frame()
check(any(t.startswith("WARNING: A MISSION IS IN PROGRESS") for t in state["text"]), "mission: warning shown in the list")
names = list_names()
for _ in range(names.index("replay.rep")): frame([0x28]); frame()
frame([0x0D]); frame()
check(rd8(MODE) == 0 and any("PRESS ENTER AGAIN" in t for t in state["text"]), "mission: first Enter only asks")
frame([0x0D]); frame()
check(rd8(MODE) == 1 and status_line() is not None, "mission: second Enter opens the editor")
exit_ed()
wr32(0xA49960 + 0x40, 0)
frame([0x75]); frame(); frame([0x0D]); frame()
check(not any(t.startswith("NOTE:") for t in state["text"]) and not any("MISSION" in t for t in state["text"]),
      "no mission: no note / warning under the list")
rows = [t for t in state["text"] if t.endswith(" KB")]
check(len(rows) == len(list_names()) and not any("PROJECT" in t or "REPLAY" in t or "KEYS" in t for t in state["text"][1:]),
      "every row (.rep and .prj) shows only size + date: %s" % rows[:4])
frame([0x75]); frame()
# ---------------- SUB 1 (second replay merged into the project) -----------------
from repparse import frames as _frames
def slot_frames():
    """frames in the game's slots, in play order (status 1 slots then the status 2 one)"""
    st = [rd8(BUFSTATUS + i) for i in range(8)]
    order = [i for i in range(8) if st[i] == 1] + [i for i in range(8) if st[i] == 2]
    out = []
    for i in order:
        b = bytes(uc.mem_read(BUFFERS + i * 100000, 100000))
        for fr in _frames([b]):
            out.append([(t, raw, i) for t, _b, _o, raw in fr])
    return out
VEHT = (1, 2, 15, 16, 17, 18)
def merged_ok(frs):
    """one GENERAL/CLOCK/WEATHER/TIMER per frame, one packet per entity, indices inside the
    pools, PED_HEADER (+ CLOTHES for the player) before a ped's first PED_UPDATE in every buffer"""
    errs = []
    seen, last_buf = set(), None
    for k, fr in enumerate(frs):
        if fr and fr[0][2] != last_buf: seen, last_buf = set(), fr[0][2]
        ts = [t for t, _r, _b in fr]
        for t in (5, 6, 7, 9):
            if ts.count(t) != 1: errs.append("frame %d: %d x type %d" % (k, ts.count(t), t))
        vs = [r[1] for t, r, _b in fr if t in VEHT]
        pu = [r[1] for t, r, _b in fr if t == 4]
        if len(vs) != len(set(vs)) or any(v >= 110 for v in vs): errs.append("frame %d: vehicles %s" % (k, vs))
        if len(pu) != len(set(pu)) or any(v >= 140 for v in pu): errs.append("frame %d: peds %s" % (k, pu))
        for i, (t, r, _b) in enumerate(fr):
            if t == 3: seen.add(r[1])
            if t == 19 and (i == 0 or fr[i - 1][0] != 3): errs.append("frame %d: CLOTHES without its header" % k)
            if t == 4 and r[1] not in seen: errs.append("frame %d: PED_UPDATE %d before its header" % (k, r[1]))
    return errs[:3]
def frames_total():
    sl = status_line()
    return int(sl.split("FRAME ")[1].split(" / ")[1].split()[0]) if sl else None
for _ in range(10): frame()
open_from_menu(0, "replay.rep")
check(rd8(MODE) == 1 and frames_total() == NFR, "sub: fresh project, %s frames" % frames_total())
frame([0x22]); frame()                                     # (PgDn: harmless)
frame([0x24]); frame()
for _ in range(2): frame([0x10, 0x27]); frame([0x10])       # frame 60
frame([ord('K')]); frame()                                 # camera key at main frame 60
check("KEYFRAMES 1" in hudline("KEYFRAMES") and "FRAME 61" in hudline("KEYFRAMES"), "sub: camera key at frame 61")
for _ in range(3): frame([0x28]); frame()                  # Down x3: no SUB 1 track yet -> CAMERA again
check("KEYFRAMES" in hudline("KEYFRAMES") and "SUB 1" not in state["text"], "no SUB 1 track before a sub is added: %s" % hudline("START"))
frame([ord('N')]); frame()
names = list_names()
check(any(t.startswith("ADD SUB 1 - SELECT") for t in state["text"]) and names and all(n.endswith(".rep") for n in names),
      "K opens the sub picker with .rep files only: %s" % names)
check(rd8(MODE) == 1, "editor playback stays while picking")
frame([0x08]); frame()
check(not any(t.startswith("ADD SUB 1") for t in state["text"]) and rd8(MODE) == 1 and status_line()
      and "SUB 1" not in state["text"], "Backspace cancels the picker, still no SUB 1 track")
frame([ord('N')]); frame()
names = list_names()
for _ in range(names.index("old.rep")): frame([0x28]); frame()
frame([0x0D]); frame()
check(toast_with("SUB 1 ADDED - old.rep"), "Enter adds old.rep as SUB 1: %s" % toast_with("SUB"))
check("SUB 1: old.rep" in hudline("START") and "START +0 FRAMES" in hudline("START") and "SUB 1" in state["text"],
      "the SUB 1 track appears and is selected: %s" % hudline("START"))
frame([ord('N')]); frame()
check(any(t.startswith("ADD SUB 2 - SELECT") for t in state["text"]), "N again: picker for SUB 2")
frame([0x08]); frame()
check("SUB 2" not in state["text"] and "SUB 1" in state["text"], "Backspace: still only SUB 1")
check(frames_total() == NFR and rd8(MODE) == 1, "same length at offset 0 (%s frames)" % frames_total())
frs = slot_frames()
check(not merged_ok(frs), "merged frames follow the playback rules %s" % merged_ok(frs))
peds = set(r[1] for fr in frs for t, r, _b in fr if t == 4)
hdr_types = set((r[1], r[4]) for fr in frs for t, r, _b in fr if t == 3)
check(len(peds) >= 2 and 0 in peds, "two players in the merged frames (ped slots %s, headers %s)" % (sorted(peds), sorted(hdr_types)))
nveh_main = len(set(r[1] for f in pframes(rep_bufs) for t, _b, _o, r in f if t in VEHT))
nveh = len(set(r[1] for fr in frs for t, r, _b in fr if t in VEHT))
check(nveh >= min(2 * nveh_main, nveh_main + 1), "sub vehicles merged with new slots (%d main, %d merged)" % (nveh_main, nveh))
vmap = [struct.unpack("<i", bytes(uc.mem_read(0x97F680 + 4 * i, 4)))[0] for i in range(110)]
pmap = [struct.unpack("<i", bytes(uc.mem_read(0x97F838 + 4 * i, 4)))[0] for i in range(140)]
used_v = set(r[1] for fr in frs for t, r, _b in fr if t in VEHT)
check(all(vmap[i] >= 0 for i in used_v) and all(pmap[i] >= 0 for i in peds) and len(set(vmap[i] for i in used_v)) == len(used_v),
      "pool maps rebuilt for every project index (vehicles %s, peds %s)" % (sorted(used_v), sorted(peds)))
# move the sub 1 s later: the project gets longer at the end, keys stay on the main
frame([0x10, 0xDD]); frame([0x10])
n_late = frames_total()
check(toast_with("SUB 1 START +") and n_late > NFR + 20, "Shift+] -> sub +1 s, project longer (%s frames)" % n_late)
frame([0x26]); frame(); frame([0x26]); frame(); frame([0x26]); frame()   # back to CAMERA
check("FRAME 61" in hudline("KEYFRAMES") or "KEYFRAMES 1" in hudline("KEYFRAMES"), "key unchanged with a later sub")
for _ in range(3): frame([0x28]); frame()
frame([0x10, 0xDB]); frame([0x10]); frame([0x10, 0xDB]); frame([0x10])
n_early = frames_total()
check(toast_with("SUB 1 START -") and n_early > NFR + 20, "Shift+[ x2 -> sub -1 s, project starts earlier (%s frames)" % n_early)
frs = slot_frames()
check(not merged_ok(frs), "merged frames with a pre-main part follow the rules %s" % merged_ok(frs))
if SMOOTH:     # sub packets are its state at the corrected moment: frames j, j+1 blended by w
    _MF = list(pframes(rep_bufs))
    _main_peds = set(r[1] for f in _MF for t, _b, _o, r in f if t == 4)
    _main_veh = set(r[1] for f in _MF for t, _b, _o, r in f if t in VEHT)
    _byt = {struct.unpack_from("<I", r, 4)[0]: fr for fr in frs for t, r, _b in fr if t == 9}   # main frames: TIMER = the main's
    nchk = nbl = bad = 0; why = ""
    for i in range(60, min(NFR - 2, 400)):
        R = CT[i] + 1000                                   # sub (= main recording, 1 s earlier) at that moment
        j = max(q for q in range(len(CT)) if CT[q] <= R) if R >= CT[0] else 0
        if j + 1 >= len(CT): break
        w = (R - CT[j]) / (CT[j + 1] - CT[j])
        for _ty, _mo in ((4, 24), (1, 4), (2, 4), (15, 4), (17, 4)):
            A = {r[1]: r for t, _b, _o, r in _MF[j] if t == _ty}; B = {r[1]: r for t, _b, _o, r in _MF[j + 1] if t == _ty}
            cands = []
            for q in A:
                if q not in B: cands.append((list(struct.unpack_from("<3f", A[q], _mo)), 0.0)); continue   # not in j+1: as recorded
                pa = struct.unpack_from("<3f", A[q], _mo); pb = struct.unpack_from("<3f", B[q], _mo)
                if math.dist(pa, pb) > 0.15 * max(1, _T[j + 1] - _T[j]): cands.append((list(pa), 0.0)); continue   # a jump: not blended
                cands.append(([x + (y - x) * w for x, y in zip(pa, pb)], math.dist(pa, pb)))
            subs_here = [r for t, r, _b in _byt.get(_T[i], []) if t == _ty and r[1] not in (_main_peds if _ty == 4 else _main_veh)]
            for r in subs_here:
                pos = struct.unpack_from("<3f", r, _mo)
                rv = struct.unpack_from("<3b", r, _mo + 12); fv = struct.unpack_from("<3b", r, _mo + 15)
                nchk += 1
                best = min(cands, key=lambda c: math.dist(c[0], pos)) if cands else None
                if not best or math.dist(best[0], pos) > 2e-3 or abs(math.hypot(*rv) - 127) > 2 or abs(math.hypot(*fv) - 127) > 2:
                    bad += 1; why = why or "frame %d w %.2f pos %s best %s" % (i, w, pos, best)
                elif 0.2 < w < 0.8 and best[1] > 0.05: nbl += 1
    check(nchk > 100 and bad == 0 and nbl > 20,
          "SMOOTH: sub peds / vehicles = blend of sub frames j, j+1 at the corrected moment (%d checked, %d mid-blend, %d bad %s)" % (nchk, nbl, bad, why))
# SA keeps entities missing from a frame: after the sub's end its slots get DELETED packets
main_peds = set(r[1] for f in pframes(rep_bufs) for t, _b, _o, r in f if t == 4)
sub_peds = set(r[1] for fr in frs for t, r, _b in fr if t == 4) - main_peds
frame([0x23]); frame()
frs_end = slot_frames()
dels = set(struct.unpack_from("<h", r, 2)[0] for fr in frs_end for t, r, _b in fr if t == 14)
alive_end = set(r[1] for t, r, _b in frs_end[-1] if t == 4)
check(sub_peds and sub_peds <= dels and not (sub_peds & alive_end),
      "after the sub ends its peds %s are deleted (DELETED_PED %s)" % (sorted(sub_peds), sorted(dels)))
frame([0x24]); frame()
for _ in range(3): frame([0x26]); frame()
frame([0x21]); frame()                                     # PgUp: select / go to the key
sel = hudline("KEYFRAMES")
kfr = int(sel.split("FRAME ")[1].split()[0]) if "FRAME " in sel else -1
check(kfr > 61 + 20, "the camera key moved with the main start (now frame %d)" % kfr)
# ---- camera target: the SUB 1 player (old.rep = the same recording, 1 s earlier here)
MF = list(pframes(rep_bufs))
MT, _tl = [], 0
for fr in MF:
    for ty, _b, _o, raw in fr:
        if ty == 9: _tl = struct.unpack_from("<I", raw, 4)[0]
    MT.append(_tl)
MP = [struct.unpack_from("<3f", [raw for ty, _b, _o, raw in fr if ty == 5][0], 0x4C) for fr in MF]
def pos_at(T):                                             # main player at main time T (interpolated)
    if T <= MT[0]: return MP[0]
    for i in range(len(MT) - 1):
        if MT[i] <= T < MT[i + 1] or (T >= MT[i] and MT[i + 1] <= MT[i]):
            if MT[i + 1] <= MT[i]: continue
            u = (T - MT[i]) / (MT[i + 1] - MT[i])
            return [MP[i][k] + (MP[i + 1][k] - MP[i][k]) * u for k in range(3)]
    return MP[-1]
pre = kfr - 61                                             # project frame of the main start
def main_at(f): return MP[f - pre]
def ct_pos(ms):                                            # main player at corrected time ms (CT axis)
    if ms <= CT[0]: return MP[0]
    for i in range(len(CT) - 1):
        if CT[i] <= ms < CT[i + 1]:
            u = (ms - CT[i]) / (CT[i + 1] - CT[i])
            return [MP[i][k] + (MP[i + 1][k] - MP[i][k]) * u for k in range(3)]
    return MP[-1]
def sub_at(f):                                             # SUB 1 starts 1 s before the main
    return ct_pos(CT[f - pre] + 1000) if SMOOTH else pos_at(MT[f - pre] + 1000)
def aim_err(P):
    fw, pc = camfwd(), campos()
    d = [P[0] - pc[0], P[1] - pc[1], P[2] + 0.6 - pc[2]]
    n = math.sqrt(sum(x * x for x in d)); d = [x / n for x in d]
    return 1 - sum(a * b for a, b in zip(fw, d))
frame([0x10, ord('T')]); frame([0x10])
check(toast_with("KEYFRAME 1: TARGET SUB 1 (USED BY LOOK / FOLLOW)"), "Shift+T on a FREE key: target SUB 1: %s" % toast_with("KEYFRAME"))
check("(SUB 1)" in hudline("KEYFRAMES") and "1" in state["text"], "HUD and timeline show SUB 1: %s" % hudline("KEYFRAMES"))
for _ in range(3): frame([ord('T')]); frame()
check(toast_with("KEYFRAME 1: LOOK AT PLAYER (SUB 1)"), "T -> LOOK AT PLAYER (SUB 1): %s" % toast_with("KEYFRAME"))
for _ in range(10): frame([0x27]); frame()
f = shown()
dsm = math.dist(sub_at(f), main_at(f))
check(aim_err(sub_at(f)) < 1e-3, "LOOK aims at the SUB 1 player (err %.2g, %.1f m from the main player)" % (aim_err(sub_at(f)), dsm))
frame([0x21]); frame(); frame([0x10, ord('T')]); frame([0x10])
check(toast_with("KEYFRAME 1: TARGET MAIN PLAYER") and "(SUB" not in hudline("KEYFRAMES"), "Shift+T wraps to MAIN PLAYER (one sub)")
for _ in range(10): frame([0x27]); frame()
check(aim_err(main_at(f)) < 1e-3, "MAIN again: aims at the main player")
frame([0x21]); frame(); frame([0x10, ord('T')]); frame([0x10])
frame([ord('T')]); frame()
check(toast_with("KEYFRAME 1: FOLLOW & LOOK AT PLAYER (SUB 1)"), "T -> FOLLOW & LOOK (SUB 1): %s" % toast_with("KEYFRAME"))
for _ in range(10): frame([0x27]); frame()
f1, pc1 = shown(), campos()
for _ in range(5): frame([0x27]); frame()
f2, pc2 = shown(), campos()
o1 = [pc1[k] - sub_at(f1)[k] for k in range(3)]; o2 = [pc2[k] - sub_at(f2)[k] for k in range(3)]
check(max(abs(o1[k] - o2[k]) for k in range(3)) < 2e-2 and aim_err(sub_at(f2)) < 1e-3,
      "FOLLOW & LOOK (SUB 1): same offset to the SUB 1 player, aims at it %s %s" % (o1, o2))
# second key at f2 (inherits FOLLOW & LOOK, SUB 1) -> MAIN: the camera there stays, the look turns over
frame([ord('K')]); frame()
check(toast_with("KEYFRAME 2 ADDED") and "(SUB 1)" in hudline("KEYFRAMES"), "new key inherits the target: %s" % hudline("KEYFRAMES"))
frame([0x10, ord('T')]); frame([0x10])
pc2b = campos()
check(toast_with("KEYFRAME 2: TARGET MAIN PLAYER") and max(abs(pc2b[k] - pc2[k]) for k in range(3)) < 2e-2
      and aim_err(main_at(f2)) < 1e-3, "key 2 -> MAIN: camera stays, aims at the main player")
frame([0x21]); frame()
for _ in range(7): frame([0x27]); frame()
fm = shown(); u = (fm - (kfr - 1)) / (f2 - (kfr - 1))
blend = [sub_at(fm)[k] + (main_at(fm)[k] - sub_at(fm)[k]) * u for k in range(3)]
check(aim_err(blend) < 1e-3, "between the keys the look turns from SUB 1 to MAIN (u %.2f, err %.2g)" % (u, aim_err(blend)))
frame([0x22]); frame(); frame([0x2E]); frame()             # PgDn: key 2, Del
check("KEYFRAMES 1" in hudline("KEYFRAMES"), "key 2 deleted: %s" % hudline("KEYFRAMES"))
frame([0x21]); frame()
check("(SUB 1)" in hudline("KEYFRAMES") and ("FRAME %d" % kfr) in hudline("KEYFRAMES"), "key 1: FOLLOW & LOOK (SUB 1)")
frame([0x24]); frame()
check(shown() == 0 and "NO MAIN HERE" in (status_line() or "") or "CAM KEYFRAMES" in (status_line() or ""),
      "before the main start: hint when no camera key applies: %s" % status_line())
nsub_files = len([k for k in FS if k[1].endswith(".prj")])
frame([0x77]); frame()
SUBP = newest_prj()
pj5 = bytes(FS[("docs", SUBP)])[:-clo_tail(2)]
tail_name = pj5[-(4 + 260 + 4 + 4 + len(bytes(FS[("docs", "old.rep")]))):]
nsub = struct.unpack_from("<I", tail_name, 0)[0]
nm = tail_name[4:264].split(b"\0")[0]
off, ssz = struct.unpack_from("<iI", tail_name, 264)
check(nsub == 1 and nm == b"old.rep" and off == -1000 and ssz == len(FS[("docs", "old.rep")])
      and tail_name[272:] == bytes(FS[("docs", "old.rep")]), "F8 saves v6 with SUB 1 (name, offset %d, the sub .rep)" % off)
exit_ed()
names = open_from_menu(0, SUBP)
check(rd8(MODE) == 1 and frames_total() == n_early, "reopened project has the sub (%s frames)" % frames_total())
for _ in range(3): frame([0x28]); frame()
check("SUB 1: old.rep" in hudline("START") and "START -" in hudline("START") and "FRAMES" in hudline("START"), "sub restored: %s" % hudline("START"))
for _ in range(3): frame([0x26]); frame()
frame([0x21]); frame()
sel = hudline("KEYFRAMES")
check(("FRAME %d" % kfr) in sel, "camera key restored on the same main moment: %s" % sel)
check("FOLLOW & LOOK AT PLAYER (SUB 1)" in sel, "the key's target SUB 1 is saved / loaded: %s" % sel)
frs = slot_frames()
check(not merged_ok(frs) and len(set(r[1] for fr in frs for t, r, _b in fr if t == 4)) >= 2, "reopened: merged frames, two players")
# a start mark inside the project: opening it refills the window before the mark; the window's
# first frame (PED_HEADERs, deletes) .. the mark are played, not jumped over (main player missing)
for _ in range(3): frame([0x26]); frame()
frame([0x24]); frame()
for _ in range(5): frame([0x10, 0x27]); frame([0x10])
f_in = shown()
frame([ord('I')]); frame(); frame([0x76]); frame()
exit_ed()
state["timers"] = []
open_from_menu(0, SUBP)
frs_in = slot_frames()
win_times = [struct.unpack_from("<I", r, 4)[0] for fr in frs_in for t, r, _b in fr if t == 9]
played = [t for t in state["timers"] if t in win_times]
fr_slot_of = [fr[0][2] for fr in frs_in]
k0 = win_times.index(played[0]) if played else -1
check(shown() == f_in and played and win_times[k0:k0 + len(played)] == played and (k0 == 0 or fr_slot_of[k0 - 1] != fr_slot_of[k0]),
      "opened at the start mark %d: played from the first frame of its slot (%d frames, headers there)" % (f_in, len(played)))
frame([0x10, ord('I')]); frame([0x10]); frame([0x76]); frame()        # start mark cleared again, saved
# remove: Del twice on the SUB track
for _ in range(3): frame([0x28]); frame()
frame([0x2E]); frame()
check(toast_with("DEL AGAIN") and frames_total() == n_early, "Del once only asks")
frame([0x2E]); frame()
check(toast_with("SUB 1 REMOVED") and frames_total() == NFR and "SUB 1" not in state["text"] and "KEYFRAMES" in hudline("KEYFRAMES"),
      "Del again removes SUB 1 and its track (%s frames)" % frames_total())
for _ in range(3): frame([0x26]); frame()
frame([0x21]); frame()
check("FRAME 61" in hudline("KEYFRAMES"), "key back on frame 61 without the sub: %s" % hudline("KEYFRAMES"))
check("(SUB" not in hudline("KEYFRAMES"), "its sub removed: the key looks at the main player again")
frs = slot_frames()
check(not merged_ok(frs) and set(r[1] for fr in frs for t, r, _b in fr if t == 4) <= set(r[1] for f in pframes(rep_bufs) for t, _b, _o, r in f if t == 4),
      "without the sub only the main peds remain")
exit_ed(); frame([0x75]); frame()                          # unsaved -> second F6
# PLAY of the project with the sub
VLIVE.clear(); state["timers"] = []
open_from_menu(1, SUBP)
nplay, pls, stale, stale_idx = 0, set(), [0], set()
while rd8(MODE) == 1 and nplay < n_early + 300:
    if nplay % 50 == 0:
        for fr in slot_frames(): pls.update(r[1] for t, r, _b in fr if t == 4)
    nplay += 1; frame()
    old = {i: state["plays"] - v for i, v in VLIVE.items() if state["plays"] - v > 3}
    if old: stale.append(max(old.values())); stale_idx.update(old)
# recorded frames, not displayed ones: SMOOTH plays by time, a recording faster than the display (33 ms here) has fewer of those
nrec = len(set(state["timers"]))
check(rd8(MODE) != 1 and nrec == n_early and len(pls) >= 2, "PLAY .prj with SUB 1: whole range played (%d of %d recorded frames, %d displayed), two players %s"
      % (nrec, n_early, nplay, sorted(pls)))
check(max(stale) <= 3, "PLAY .prj with SUB 1: no vehicle left without updates (deleted ones are deleted; max %d frames stale, idx %s)"
      % (max(stale), stale_idx))
for _ in range(10): frame()

# ---------------- SUB 2 / SUB 3 -------------------------------------------------
def pick_rep(name):
    names = list_names()
    for _ in range(names.index(name)): frame([0x28]); frame()
    frame([0x0D]); frame()
def players(frs):
    return sorted(set(r[1] for fr in frs for t, r, _b in fr if t == 4))
for _ in range(10): frame()
open_from_menu(0, "replay.rep")
frame([ord('N')]); frame(); pick_rep("old.rep")
check(toast_with("SUB 1 ADDED - old.rep"), "multi: SUB 1 added")
frame([0x10, 0xDD]); frame([0x10])                         # SUB 1 +1 s
frame([ord('N')]); frame()
check(any(t.startswith("ADD SUB 2 - SELECT") for t in state["text"]), "multi: N -> picker for SUB 2")
pick_rep("old.rep")
check(toast_with("SUB 2 ADDED - old.rep") and "SUB 2" in state["text"] and "SUB 2: old.rep" in hudline("START"),
      "multi: SUB 2 added, its track selected: %s" % hudline("START"))
frame([0x10, 0xDB]); frame([0x10]); frame([0x10, 0xDB]); frame([0x10])   # SUB 2 -2 s
check(toast_with("SUB 2 START -"), "multi: SUB 2 moved on its own track")
n2 = frames_total()
check(n2 >= NFR + 70, "multi: project covers SUB 2 (-2 s) and SUB 1 (+1 s): %s frames" % n2)
frame([0x24]); frame()
for _ in range(4): frame([0x10, 0x27]); frame([0x10])     # project start (= main -2 s) + 4 s: main +2 s, SUB 1 (+1 s) and SUB 2 all on
frs = slot_frames()
check(not merged_ok(frs) and len(players(frs)) >= 3, "multi: merged frames follow the rules, three players %s" % players(frs))
frame([ord('N')]); frame(); pick_rep("old.rep")
check(toast_with("SUB 3 ADDED") and frames_total() >= n2, "multi: SUB 3 added")
for _ in range(20): frame([0x27]); frame()
frs = slot_frames()
check(not merged_ok(frs) and len(players(frs)) >= 4, "multi: four players %s" % players(frs))
frame([0x77]); frame()
MP = newest_prj()
nb = bytes(FS[("docs", MP)])[:-clo_tail(4)]
src_len = len(FS[("docs", "old.rep")])
check(nb[-(3 * (268 + src_len) + 4):][:4] == struct.pack("<I", 3), "multi: F8 saves 3 subs in the project")
exit_ed()
open_from_menu(0, MP)
check(rd8(MODE) == 1 and all(("SUB %d" % k) in state["text"] for k in (1, 2, 3)), "multi: reopened with SUB 1..3")
for _ in range(4): frame([0x10, 0x27]); frame([0x10])       # 4 s: after the main start
frame([ord('K')]); frame()
for _ in range(3): frame([0x10, ord('T')]); frame([0x10])
check(toast_with("KEYFRAME 1: TARGET SUB 3"), "multi: Shift+T x3 -> SUB 3: %s" % toast_with("KEYFRAME"))
for _ in range(10): frame([0x27]); frame()
frame([ord('K')]); frame()
for _ in range(3): frame([0x10, ord('T')]); frame([0x10])   # inherits SUB 3 -> MAIN -> SUB 1 -> SUB 2
check(toast_with("KEYFRAME 2: TARGET SUB 2"), "multi: key 2 -> SUB 2: %s" % toast_with("KEYFRAME"))
for _ in range(4): frame([0x28]); frame()                  # SUB 2 (tracks: CAM WEATHER TIME SUB1 SUB2)
check("SUB 2: old.rep" in hudline("START") and "START -" in hudline("START") and "FRAMES" in hudline("START"), "multi: SUB 2 offset restored: %s" % hudline("START"))
frame([0x2E]); frame(); frame([0x2E]); frame()
check(toast_with("SUB 2 REMOVED") and "SUB 3" not in state["text"] and "SUB 2" in state["text"], "multi: Del twice removes SUB 2, SUB 3 becomes SUB 2")
check("START +0 FRAMES" in hudline("START"), "multi: the old SUB 3 (offset 0) is now SUB 2: %s" % hudline("START"))
frs = slot_frames()
check(not merged_ok(frs), "multi: frames still valid after the removal")
for _ in range(4): frame([0x26]); frame()
frame([0x24]); frame(); frame([0x22]); frame()
check("SELECTED 1" in hudline("KEYFRAMES") and "(SUB 2)" in hudline("KEYFRAMES"), "multi: the SUB 3 key now looks at SUB 2: %s" % hudline("KEYFRAMES"))
frame([0x22]); frame()
check("SELECTED 2" in hudline("KEYFRAMES") and "(SUB" not in hudline("KEYFRAMES"), "multi: the removed SUB 2's key -> main player: %s" % hudline("KEYFRAMES"))
exit_ed(); frame([0x75]); frame()
for _ in range(10): frame()

# ---------------- SUB looks: .txd texture swap and carcols.dat colours -----------
LOOKS = "CLEO\\ReplayEditor\\Looks\\SUB1\\"
FAKE_TXD, FAKE_TEX, ORIG_TEX = 0x388000, 0x388100, 0x388200
wr32(FAKE_TXD + 8, FAKE_TEX + 8); wr32(FAKE_TXD + 12, FAKE_TEX + 8)    # texture list (one texture)
wr32(FAKE_TEX + 8, FAKE_TXD + 8); wr32(FAKE_TEX + 12, FAKE_TXD + 8)
uc.mem_write(FAKE_TEX + 0x10, b"Body\0"); uc.mem_write(ORIG_TEX + 0x10, b"body\0")
FS[("root", LOOKS + "pcj600.txd")] = bytearray(b"txd"); touch(("root", LOOKS + "pcj600.txd"))
FS[("root", LOOKS + "carcols.dat")] = bytearray(b"# test\r\ncol\r\n10,20,30\r\n40, 50, 60   # two\r\nend\r\ncar\r\npcj600, 1,1\r\nend\r\n")
touch(("root", LOOKS + "carcols.dat"))
game_tab = bytes(range(256)) * 2
uc.mem_write(0xB4E480, game_tab)
for _ in range(10): frame()
open_from_menu(0, "replay.rep")
frame([ord('N')]); frame(); pick_rep("old.rep")
check(toast_with("SUB 1 ADDED") and state.get("txd_open") == LOOKS + "pcj600.txd", "SUB 1 looks: its .txd is read (%s)" % state.get("txd_open"))
check("pcj600.txd" in hudline("START") and "carcols.dat" in hudline("START"), "status shows the looks in use: %s" % hudline("START"))
frs = slot_frames()
main_v = set(r[1] for f in pframes(rep_bufs) for t, _b, _o, r in f if t in VEHT)
sub_v = sorted(set(r[1] for fr in frs for t, r, _b in fr if t in VEHT) - main_v)
vmap = [struct.unpack("<i", bytes(uc.mem_read(0x97F680 + 4 * i, 4)))[0] for i in range(110)]
SUBCLUMP, ATOM, GEOM, MATS, MAT = 0x389000, 0x38A000, 0x38B000, 0x38B100, 0x38B200
slot = vmap[sub_v[0]]
uc.mem_write(0x00384400 + slot, b"\x00")                    # that pool slot holds a vehicle
wr32(0x00600000 + slot * 0xA18 + 0x18, SUBCLUMP); uc.mem_write(SUBCLUMP, b"\x02")
wr32(ATOM + 0x3C, SUBCLUMP); wr32(ATOM + 0x18, GEOM); wr32(GEOM + 0x20, MATS); wr32(GEOM + 0x24, 1)
wr32(MATS, MAT); wr32(MAT, ORIG_TEX)
frame()                                                      # the sub clumps are collected after the playback
def draw(atom):
    uc.reg_write(UC_X86_REG_ESP, STACK - 4); wr32(STACK - 4, atom)
    wr32(STACK - 8, 0x00210000); uc.mem_write(0x00210000, b"\xF4")
    uc.reg_write(UC_X86_REG_ESP, STACK - 8)
    state["drawn_tex"] = None
    uc.emu_start(0x7491C0, 0x00210000)
    return state["drawn_tex"], uc.reg_read(UC_X86_REG_ESP) == STACK - 4
tex, ok = draw(ATOM)
check(ok and tex == FAKE_TEX and rd32(MAT) == ORIG_TEX, "sub vehicle: its .txd texture (same name, any case) is drawn, the material gets its own back (%x)" % (tex or 0))
wr32(ATOM + 0x3C, 0x38C000)
tex, ok = draw(ATOM)
check(ok and tex == ORIG_TEX, "other atomics: drawn with their own textures")
wr32(ATOM + 0x3C, SUBCLUMP)
def setup_render(clump, cols):
    uc.mem_write(0xB4E3F0, bytes(cols))
    uc.reg_write(UC_X86_REG_ESP, STACK - 4); wr32(STACK - 4, clump)
    state["editmat"] = None
    uc.emu_start(0x6D662B, 0x6D6630)
    return state["editmat"]
t = setup_render(SUBCLUMP, [0, 1, 5, 0])
check(t and t[0:4] == bytes([10, 20, 30, 255]) and t[4:8] == bytes([40, 50, 60, 255]) and t[20:24] == game_tab[20:24]
      and bytes(uc.mem_read(0xB4E480, 512)) == game_tab,
      "sub vehicle: its carcols.dat colours during SetEditableMaterials, the game's table after")
t = setup_render(0x38C000, [0, 1, 5, 0])
check(t and t[0:8] == game_tab[0:8], "other vehicles: the game's colours")
uc.mem_write(0x00384400 + slot, b"\x80")
del FS[("root", LOOKS + "pcj600.txd")]; del FS[("root", LOOKS + "carcols.dat")]
# <model>.dff: a model info copy in a free number, the sub's packets use it
sub_models = sorted(set(struct.unpack_from("<h", r, 0x1A)[0] for fr in frs for t, r, _b in fr if t in VEHT and r[1] in sub_v))
VM = sub_models[0]
DFF_MODELS = {"subcar": VM}
FAKE_MI, VT = 0x38D000, 0x38D400
wr32(FAKE_MI, VT); wr32(VT + 0x10, 0x38D480); wr32(VT + 0x20, MI_DELETE)
uc.mem_write(FAKE_MI + 4, b"\x11" * 0x300); wr32(FAKE_MI, VT); struct.pack_into("<h", bytearray(2), 0, 0)
uc.mem_write(FAKE_MI + 0xA, struct.pack("<h", 1234)); wr32(FAKE_MI + 0x1C, 0x38DF00)
wr32(0xA9B0C8 + 4 * VM, FAKE_MI); uc.mem_write(0x8E4CC0 + VM * 0x14 + 0x10, b"\x01")
FS[("root", LOOKS + "subcar.dff")] = bytearray(b"dff"); touch(("root", LOOKS + "subcar.dff"))
exit_ed(); frame([0x75]); frame()
for _ in range(10): frame()
open_from_menu(0, "replay.rep")
frame([ord('N')]); frame(); pick_rep("old.rep")
lg = bytes(FS.get(("root", "CLEO\\ReplayEditor\\ReplayEditor.log"), b"")).decode("latin-1")
cl = [l for l in lg.splitlines() if "subcar.dff -> model" in l]
CLONE = int(cl[-1].split("-> model ")[1].split()[0]) if cl else -1
cmi = rd32(0xA9B0C8 + 4 * CLONE) if CLONE > 0 else 0
check(CLONE > 1000 and cmi and cmi != FAKE_MI and rd32(cmi) == VT and rd32(cmi + 0x1C) == 0x38D800
      and rd8(0x8E4CC0 + CLONE * 0x14 + 0x10) == 1 and struct.unpack("<H", bytes(uc.mem_read(cmi + 8, 2)))[0] == 1000,
      "subcar.dff: copy of model %d in free number %d, its clump read, marked loaded (%s)" % (VM, CLONE, cl[-1:] ))
check(state.get("loadclump", (0, 0, 0))[1:] == (CLONE, 1234) and rd32(FAKE_MI + 0x1C) == 0x38DF00,
      "the clump is read by LoadClumpFile with the model's txd current; the original keeps its clump %s" % (state.get("loadclump"),))
frs = slot_frames()
sm = set(struct.unpack_from("<h", r, 0x1A)[0] for fr in frs for t, r, _b in fr if t in VEHT and r[1] in sub_v)
mm = set(struct.unpack_from("<h", r, 0x1A)[0] for fr in frs for t, r, _b in fr if t in VEHT and r[1] in main_v)
check(CLONE in sm and VM not in sm and (VM in mm or not mm), "sub vehicles use the copy (%s), main vehicles keep %d (%s)" % (sorted(sm), VM, sorted(mm)))
check("subcar.dff" in hudline("START"), "status lists subcar.dff: %s" % hudline("START"))
exit_ed(); frame([0x75]); frame()
check(state.get("mi_deleted") == cmi and rd32(0xA9B0C8 + 4 * CLONE) == 0 and rd8(0x8E4CC0 + CLONE * 0x14 + 0x10) == 0,
      "editor closed: the copy's RW objects deleted, its model number free again")
for _ in range(10): frame()
open_from_menu(0, "replay.rep")
frame([ord('N')]); frame(); pick_rep("old.rep")
lg = bytes(FS.get(("root", "CLEO\ReplayEditor\ReplayEditor.log"), b"")).decode("latin-1")
cl2 = [l for l in lg.splitlines() if "subcar.dff -> model" in l]
check(len(cl2) == 2 and cl2[-1] == cl[-1], "opened again: the same model copy number is used (%s)" % cl2[-1:])
exit_ed(); frame([0x75]); frame()
del FS[("root", LOOKS + "subcar.dff")]
wr32(0xA9B0C8 + 4 * VM, 0); uc.mem_write(0x8E4CC0 + VM * 0x14 + 0x10, b"\x00")
for _ in range(10): frame()


# ---------------- DELETE PROJECT -----------------------------------------------
for _ in range(10): frame()
frame([0x75]); frame()
check("DELETE PROJECT" in state["text"], "F6 menu has a third item DELETE PROJECT")
check("v1.06" in state["text"], "F6 panel header shows v1.06")
frame([0x26]); frame()                                    # Up wraps to the third item
frame([0x0D]); frame()
names = list_names()
check("v1.06" in state["text"], "file list header shows v1.06")
check(any(t.startswith("DELETE PROJECT - SELECT") for t in state["text"]) and names and all(n.endswith(".prj") for n in names),
      "DELETE PROJECT lists only .prj files: %s" % names)
idx = names.index("old.edit.prj")
for _ in range(idx): frame([0x28]); frame()
frame([0x0D]); frame()
check("DELETE THIS PROJECT?" in state["text"] and ("docs", "old.edit.prj") in FS, "Enter asks for confirmation first")
frame([0x08]); frame()
check("DELETE THIS PROJECT?" not in state["text"] and ("docs", "old.edit.prj") in FS and any(t.startswith("DELETE PROJECT - SELECT") for t in state["text"]),
      "Backspace cancels, the file is kept")
frame([0x0D]); frame(); frame([0x0D]); frame()
check(("docs", "old.edit.prj") not in FS and "DELETED old.edit.prj" in state["text"] and "old.edit.prj" not in list_names()
      and fsstate["cwd"] == "root", "Enter, Enter deletes the file and refreshes the list")
check(("docs", "replay.rep") in FS and rd8(MODE) == 0, "other files untouched, no replay started")
frame([0x08]); frame()
check("DELETE PROJECT" in state["text"] and "OPEN IN REPLAY EDITOR" in state["text"], "Backspace -> back to the main menu")
frame([0x75]); frame()

# ---------------- FIND / RENAME in the file list ---------------------------------
VK = {"-": 0xBD, ".": 0xBE, " ": 0x20}
def typ(txt):
    for ch in txt:
        if ch == "_": frame([0x10, 0xBD]); frame([0x10]); continue
        if ch.isupper(): frame([0x10, ord(ch)]); frame([0x10]); continue
        frame([VK.get(ch, ord(ch.upper()))]); frame()
def docs_list():
    return [k[1] for k in FS if k[0] == "docs" and "\\" not in k[1] and k[1].lower().endswith((".rep", ".prj"))]
def findline():
    return [t for t in state["text"] if t.startswith("FIND: ")]
FS[("docs", "ren-test.rep")] = bytearray(FS[("docs", "old.rep")]); touch(("docs", "ren-test.rep"))
for _ in range(10): frame()
frame([0x75]); frame(); frame([0x0D]); frame()                  # OPEN list
tot = len(docs_list())
cop = rd8(0x53BF44)
ctg = (0x53BF44 + 5 + struct.unpack("<i", bytes(uc.mem_read(0x53BF45, 4)))[0]) & 0xFFFFFFFF
def menu_esc(held):                                             # does Esc reach the pause menu check?
    keys.clear()
    if held: keys.add(0x1B)
    wr16(0xB733A8, 0xFF)                                        # NewKeyState.ESC (after UpdatePads)
    uc.reg_write(UC_X86_REG_ESP, STACK); uc.reg_write(UC_X86_REG_ECX, 0xBA6748)
    state["mp"] = 0
    h = uc.hook_add(UC_HOOK_CODE, lambda *_: state.__setitem__("mp", 1), begin=0x57B440, end=0x57B440)
    uc.emu_start(0x53BF44, 0x53BF49)
    uc.hook_del(h)
    ok = state["mp"] == 1 and uc.reg_read(UC_X86_REG_ESP) == STACK
    v = rd16(0xB733A8); wr16(0xB733A8, 0)
    return ok, v != 0
check(cop == 0xE8 and ctg >= 0x10000000, "the pause menu call (0x53BF44) goes to the DLL: %08X" % ctg)
check(menu_esc(True) == (True, True), "not typing: Esc reaches the pause menu")
frame([ord('F')]); frame()
check(findline() and findline()[0].startswith("FIND: _") and any(t.startswith("TYPE TO FIND") for t in state["text"]),
      "F opens the find line: %s" % findline())
check(menu_esc(True) == (True, False), "typing: Esc does not reach the pause menu (menu still runs, stack ok)")
typ("old")
want = sorted(n for n in docs_list() if "old" in n.lower())
got = list_names()
check(findline() and findline()[0].startswith("FIND: old_") and findline()[0].endswith("%d / %d FILES" % (len(want), tot))
      and (sorted(got) == want if len(want) <= 12 else len(got) == 12),
      "typing filters the list: %s %s (want %s)" % (findline(), got, want))
frame([0x0D]); frame()
check(rd8(MODE) == 0 and findline() and findline()[0].startswith("FIND: old ") and list_names() == got,
      "Enter ends typing, the filter stays, nothing opens: %s" % findline())
frame([0x08]); frame()
check(not findline() and any(t.startswith("OPEN IN REPLAY EDITOR - SELECT") for t in state["text"]) and len(list_names()) == min(tot, 12),
      "Backspace clears the filter first (still in the list)")
frame([ord('F')]); frame(); typ("zzq")
check('NO FILES MATCH "zzq"' in state["text"] and not list_names(), "no match message")
frame([0x08]); frame()
check(findline() and findline()[0].startswith("FIND: zz_"), "Backspace while typing deletes a character")
frame([0x1B]); frame()
check(not findline() and len(list_names()) == min(tot, 12), "Esc clears the find")
frame([ord('F')]); frame(); typ("REN-T"); frame([0x0D]); frame()
check(list_names() == ["ren-test.rep"], "find is case-insensitive: %s" % list_names())
# RENAME
frame([ord('R')]); frame()
check("RENAME FILE" in state["text"] and "NEW NAME: ren-test_.rep" in state["text"], "R opens the rename box with the name")
for _ in range(4): frame([0x08]); frame()
typ("done"); frame([0x0D]); frame()
check(("docs", "ren-done.rep") in FS and ("docs", "ren-test.rep") not in FS and "RENAMED ren-test.rep -  ren-done.rep" in state["text"]
      and [len(g[2]) for g in glyph_boxes("RENAMED")] == [9]
      and "RENAME FILE" not in state["text"] and fsstate["cwd"] == "root", "Enter renames the file (extension kept)")
check('NO FILES MATCH "REN-T"' in state["text"], "the renamed file no longer matches the find")
frame([0x08]); frame()
frame([ord('F')]); frame(); typ("ren-done"); frame([0x0D]); frame()
def rn_clear():
    frame([ord('R')]); frame()
    for _ in range(12): frame([0x08]); frame()
rn_clear(); typ("old"); frame([0x0D]); frame()
check("A FILE WITH THIS NAME ALREADY EXISTS" in state["text"] and "RENAME FILE" in state["text"] and ("docs", "ren-done.rep") in FS,
      "an existing name is refused, the box stays")
typ("x")
check("A FILE WITH THIS NAME ALREADY EXISTS" not in state["text"] and "NEW NAME: oldx_.rep" in state["text"], "typing clears the error")
frame([0x1B]); frame()
check(menu_esc(True) == (True, False), "the Esc that closed the box stays hidden while held")
check(menu_esc(False) == (True, True) and menu_esc(True) == (True, True), "after release: Esc reaches the pause menu again")
check("RENAME FILE" not in state["text"] and ("docs", "ren-done.rep") in FS and rd8(MODE) == 0, "Esc cancels the rename")
rn_clear(); typ("con"); frame([0x0D]); frame()
check("WINDOWS DOES NOT ALLOW THIS NAME" in state["text"], "reserved names are refused")
frame([0x1B]); frame()
rn_clear(); typ("  "); frame([0x0D]); frame()
check("ENTER A NAME" in state["text"], "an empty name is refused")
frame([0x1B]); frame()
rn_clear(); typ("Ren_Done"); frame([0x0D]); frame()
check(("docs", "Ren_Done.rep") in FS and ("docs", "ren-done.rep") not in FS, "Shift: upper case and _")
frame([0x08]); frame()
frame([ord('F')]); frame(); typ("ren_done"); frame([0x0D]); frame()
rn_clear(); typ("REN"); frame([0x10, 0xBD]); frame([0x10]); typ("DONE"); frame([0x0D]); frame()
check(("docs", "REN_DONE.rep") in FS and ("docs", "Ren_Done.rep") not in FS, "only the letter case can be changed")
frame([0x08]); frame()
del FS[("docs", "REN_DONE.rep")]
KR = "\xc7\xd1\xb1\xdb.rep"                                      # Korean name (CP949 bytes)
FS[("docs", KR)] = bytearray(FS[("docs", "old.rep")]); touch(("docs", KR))
frame([0x08]); frame(); frame([0x0D]); frame()                  # list again (newest first)
frame([0x24]); frame()
check(list_names()[0] == "??.rep", "Korean name shown as ??.rep: %s" % list_names()[:2])
frame([ord('R')]); frame()
check("NEW NAME: _.rep" in state["text"] and "??.rep" in state["text"], "Korean name: the box starts empty")
typ("kr"); frame([0x0D]); frame()
check(("docs", "kr.rep") in FS and ("docs", KR) not in FS, "Korean name renamed")
del FS[("docs", "kr.rep")]
frame([0x75]); frame()
check(not any(t.startswith("FIND") or t.startswith("RENAME") for t in state["text"]), "F6 closes the list")
frame([0x75]); frame(); frame([0x0D]); frame()
check(not findline(), "the find is cleared when the list opens again")
frame([0x75]); frame()
for _ in range(10): frame()

# ---------------- clothes from another .rep (G / Shift+G) --------------------------
def find_pick(name):                                       # in a list: F, type, Enter, then the entry
    frame([ord('F')]); frame(); typ(name); frame([0x0D]); frame()
    pick_rep(name)
def open_found(name):
    frame([0x75]); frame(); frame([0x0D]); frame(); find_pick(name)
def clo_packets(bufs):
    out = []
    for f in pframes(bufs):
        for k, (t, b, o, raw) in enumerate(f):
            if t == 3 and raw[4] == 0 and k + 1 < len(f) and f[k + 1][0] == 19: out.append((raw[1], f[k + 1][1], f[k + 1][2]))
    return out
_cp = clo_packets(rep_bufs)
MAIN_PI = _cp[0][0] if _cp else None
outfit = bytearray(FS[("docs", "replay.rep")])
for _i, _b, _o in _cp: outfit[8 + _b * 100000 + _o + 4:8 + _b * 100000 + _o + 8] = bytes([0x44, 0x33, 0x22, 0x11])
OUT_CLO = bytes(outfit[8 + _cp[0][1] * 100000 + _cp[0][2]:][:120]) if _cp else None
FS[("docs", "outfit.rep")] = outfit; touch(("docs", "outfit.rep"))
FS[("docs", "noclo.rep")] = bytearray(b"GtaSA29" + bytes(1) + bytes([9, 0, 0, 0]) + struct.pack("<I", 1000) + bytes([8, 0, 0, 0]) + bytes(100000 - 12))
touch(("docs", "noclo.rep"))
for _ in range(10): frame()
open_found("replay.rep")
for _ in range(5): frame()
check(MAIN_PI is not None, "clothes: the replay has a player PED_HEADER + CLOTHES")
# the main player is in the world: pool slot used, CPlayerPed data -> clothes desc
_slot = rd32(0x97F838 + 4 * MAIN_PI) if MAIN_PI is not None else -1
if _slot >= 140 or _slot < 0: _slot = 3; wr32(0x97F838 + 4 * MAIN_PI, _slot)
PED = 0x00500000 + _slot * 0x7C4
wr8(0x00384200 + _slot, 0x00); wr32(PED + 0x480, 0x00387000); wr32(0x00387000 + 4, 0x00387100)
state["dress"] = []
frame([ord('G')]); frame()
check(any(t.startswith("CLOTHES FOR MAIN PLAYER - SELECT A .rep FILE") for t in state["text"]), "G on the camera track: clothes list for the main player")
find_pick("noclo.rep")
check(toast_with("NO PLAYER CLOTHES IN noclo.rep") and not state["dress"], "a .rep without CLOTHES: message, nothing changes")
frame([ord('G')]); frame(); find_pick("outfit.rep")
d = state["dress"]
check(toast_with("MAIN PLAYER CLOTHES: outfit.rep") and len(d) == 2 and d[0] == ("desc", 0x00387100, OUT_CLO) and d[1] == ("rebuild", PED, 1),
      "outfit.rep chosen: the main player is dressed now (RestoreClothesDesc + RebuildPlayer) %s" % [x[:2] for x in d])
check("CLOTHES: outfit.rep" in hudline("START"), "HUD shows the clothes: %s" % hudline("START")[-40:])
hdr_main = bytes([3, MAIN_PI, 0, 0, 0, 0, 0, 0]) + bytes([19]) + bytes(119)
r, ok = new_ped(hdr_main)
check(ok and r and r[2] not in (0, 0x00386008) and bytes(uc.mem_read(r[2], 120)) == OUT_CLO,
      "main player created again: with the chosen CLOTHES %s" % (r,))
r, ok = new_ped(bytes([3, (MAIN_PI + 1) % 140, 0, 0, 0, 0, 0, 0]) + bytes([19]) + bytes(119))
check(ok and r == (0x00386000, 0, 0x00386008), "another player: its own CLOTHES %s" % (r,))
r, ok = new_ped(hdr_civ)
check(ok and r == (0x00386000, 0, 0), "civilian: unchanged")
# saved in the project (v6) and back on load / PLAY
frame([0x77]); frame()
P6 = newest_prj()
raw6 = bytes(FS[("docs", P6)])
check(struct.unpack_from("<I", raw6, 4)[0] == 9 and OUT_CLO in raw6 and b"outfit.rep" in raw6, "F8: project v6 with the clothes (%s)" % P6)
exit_ed()
if status_line(): exit_ed()                                # unsaved changes: F6 again
state["dress"] = []
open_found(P6)
for _ in range(3): frame()
d = state["dress"]
check("CLOTHES: outfit.rep" in hudline("START") and all(x[0] != "desc" or x[2] == OUT_CLO for x in d),
      "reopened: clothes outfit.rep loaded (%d dress calls: only if the player is already there)" % len(d))
# (window player: the playback start rebuilt the pool maps) - the player in the world again
_slot = rd32(0x97F838 + 4 * MAIN_PI)
if _slot >= 140 or _slot < 0: _slot = 3; wr32(0x97F838 + 4 * MAIN_PI, _slot)
PED = 0x00500000 + _slot * 0x7C4
wr8(0x00384200 + _slot, 0x00); wr32(PED + 0x480, 0x00387000); wr32(0x00387000 + 4, 0x00387100)
r, ok = new_ped(hdr_main)
check(ok and r and bytes(uc.mem_read(r[2], 120)) == OUT_CLO, "reopened: created with the chosen CLOTHES")
state["dress"] = []
frame([0x10, ord('G')]); frame([0x10])
d = state["dress"]
check(toast_with("MAIN PLAYER CLOTHES: RECORDED") and len(d) == 2 and d[0][2] != OUT_CLO and d[0][2][0] == 19,
      "Shift+G: back to the recorded clothes, dressed now")
r, ok = new_ped(hdr_main)
check(ok and r == (0x00386000, 0, 0x00386008), "after Shift+G: created with its own CLOTHES")
check("CLOTHES:" not in hudline("START"), "HUD: no clothes line")
exit_ed()
if status_line(): exit_ed()                                # unsaved changes: F6 again
# the clothes of a sub's player (SUB 1 track), moved / removed with the sub
open_found("replay.rep")
frame([ord('N')]); frame(); find_pick("old.rep")
check(toast_with("SUB 1 ADDED"), "clothes: SUB 1 added")
state["dress"] = []
frame([ord('G')]); frame()
check(any(t.startswith("CLOTHES FOR SUB 1 - SELECT A .rep FILE") for t in state["text"]), "G on the SUB 1 track: clothes list for SUB 1")
find_pick("outfit.rep")
check(toast_with("SUB 1 CLOTHES: outfit.rep") and "CLOTHES: outfit.rep" in hudline("START"), "SUB 1 clothes set: %s" % hudline("START")[-40:])
_frs = slot_frames()
_sub_pi = sorted(set(r[1] for fr in _frs for t, r, _b in fr if t == 3 and r[4] == 0) - {MAIN_PI})
check(len(_sub_pi) == 1, "the SUB 1 player has its own ped index %s" % _sub_pi)
if _sub_pi:
    r, ok = new_ped(bytes([3, _sub_pi[0], 0, 0, 0, 0, 0, 0]) + bytes([19]) + bytes(119))
    check(ok and r and bytes(uc.mem_read(r[2], 120)) == OUT_CLO, "SUB 1 player created with the chosen CLOTHES")
    r, ok = new_ped(hdr_main)
    check(ok and r == (0x00386000, 0, 0x00386008), "the main player keeps its own CLOTHES")
frame([0x2E]); frame(); frame([0x2E]); frame()             # Del twice: remove SUB 1
check(toast_with("SUB 1 REMOVED"), "SUB 1 removed")
if _sub_pi:
    r, ok = new_ped(bytes([3, _sub_pi[0], 0, 0, 0, 0, 0, 0]) + bytes([19]) + bytes(119))
    check(ok and r == (0x00386000, 0, 0x00386008), "removed sub: its clothes are gone")
exit_ed()
if status_line(): exit_ed()                                # unsaved changes: F6 again
wr8(0x00384200 + _slot, 0x80)
for k in (("docs", "outfit.rep"), ("docs", "noclo.rep"), ("docs", P6)): FS.pop(k, None)

# ---------------- MUSIC track (U / K / DEL / [ ] / , . / M, project v7) --------------
def mp3_frames(n, mono=False, hz48=False):                 # silent MPEG-1 layer III frames, 128 kbit/s
    fr = bytes([0xFF, 0xFB, 0x94 if hz48 else 0x90, 0xC0 if mono else 0x00])
    return (fr + bytes((384 if hz48 else 417) - 4)) * n
SONG_N = 600 * 1152                                        # 15.67 s at 44.1 kHz
for nm, data in (("song.mp3", b"ID3\x03\x00\x00\x00\x00\x01\x00" + bytes(128) + mp3_frames(600)),
                 ("mono48.mp3", mp3_frames(60, mono=True, hz48=True)), ("bad.mp3", b"not an mp3 file " * 40)):
    FS[("docs", nm)] = bytearray(data); touch(("docs", nm))
def labels():
    return [t for t in state["text"] if t in ("CAMERA", "WEATHER", "TIME", "MUSIC") or t.startswith("SUB ") and len(t) == 5]
def mus_line():
    return next((t for t in state["text"] if t.startswith("START ") and "MUSIC: " in t), "")
def pcm_alloc(n):                                          # the PCM buffer of a song of n stereo frames
    return [a for a, sz in ALLOCS if sz == n * 4][-1]
def pattern(addr, n):                                      # L = index & 0x7FFF, R = index >> 15: blocks show where they start
    uc.mem_write(addr, b"".join(struct.pack("<hh", i & 0x7FFF, i >> 15) for i in range(n)))
def first_block(after_resets):
    b = [d for ms, r, d in WO.get("blocks", []) if r == after_resets]
    if not b: return None
    l, r = struct.unpack_from("<hh", b[0], 0)
    return (r << 15) | l, b[0]
def stime():                                               # status line time of the shown frame (ms)
    t = status_line().split()[1]; m, s = t.split(":"); return int(m) * 60000 + int(float(s) * 1000)
for _ in range(10): frame()
open_from_menu(0, "replay.rep")
frame([ord('N')]); frame(); pick_rep("old.rep")
check(toast_with("SUB 1 ADDED") and labels() == ["CAMERA", "WEATHER", "TIME", "SUB 1"], "music test: editor with SUB 1, no MUSIC track %s" % labels())
frame([ord('M')]); frame()
check(toast_with("NO MUSIC - U: ADD AN .mp3"), "M without music: message only")
frame([ord('U')]); frame()
check(any(t == "ADD MUSIC - SELECT AN .mp3 FILE" for t in state["text"]) and sorted(n for n in list_names() if " " not in n) == ["bad.mp3", "mono48.mp3", "song.mp3"],
      "U: the .mp3 files of the user folder %s" % list_names())
pick_rep("bad.mp3")
check(toast_with("NOT A PLAYABLE .mp3: bad.mp3") and "MUSIC" not in labels(), "not an mp3: message, no MUSIC track")
for _ in range(20): frame([0x27]); frame()
f_add, t_add = shown(), stime()
frame([ord('U')]); frame(); pick_rep("song.mp3")
ml = mus_line()
check(toast_with("MUSIC ADDED - song.mp3") and labels() == ["CAMERA", "WEATHER", "TIME", "MUSIC", "SUB 1"]
      and "LENGTH 00:15.67" in ml and "VOLUME 80%" in ml and "START +" in ml,
      "song.mp3 (ID3 tag, 600 frames): MUSIC track after TIME, 15.67 s, volume 80%%: %s %s" % (labels(), ml))
PCM = pcm_alloc(SONG_N); pattern(PCM, SONG_N)
frame([0xBE]); frame(); frame([0xBE]); frame()
check("VOLUME 100%" in mus_line() and toast_with("MUSIC VOLUME 100%"), ". twice: volume 100%")
r0 = WO.get("resets", 0)
frame([0x20])
for _ in range(15): frame()
fb = first_block(WO.get("resets", 0)) if WO.get("open") else None
check(WO.get("fmt") == (1, 2, 44100, 176400, 4, 16, 0) and fb is not None and fb[0] < 44100 * 0.06,
      "Space: waveOut 44.1 kHz stereo 16-bit, the song from its start (frame %s)" % (fb[0] if fb else None))
frame([0x20]); frame()
nw = WO.get("writes", 0); frame(); frame()
check(WO.get("writes", 0) == nw and WO.get("resets", 0) > r0, "Space (pause): the music stops")
t1 = stime()
for _ in range(2): frame([0x10, 0x27]); frame([0x10])
t2 = stime()
frame([0x20]); frame(); frame()
fb = first_block(WO.get("resets", 0))
exp = (t2 - t_add) * 44.1
check(fb is not None and abs(fb[0] - exp) < 44.1 * 80, "seek + play: the song from the time on screen (%s, expected %d)" % (fb[0] if fb else None, exp))
for _ in range(30): frame()
fbn = first_block(WO.get("resets", 0))                   # the last (re)start of the music
mus_off = ((WO.get("played", 0) + (fbn[0] if fbn else 0)) / 44.1 - (stime() - t_add)) if fbn else 1e9
check(abs(mus_off) < (150 if SMOOTH else 250), "playing on: the music stays with the replay (%.0f ms off)" % mus_off)
frame([0x32]); frame(); nw = WO.get("writes", 0); frame(); frame()
check(WO.get("writes", 0) == nw, "speed x0.5: the music stops")
frame([0x33]); frame(); frame()
check(WO.get("writes", 0) > nw, "speed x1 again: the music plays")
frame([ord('M')]); frame(); frame(); frame(); frame(); frame(); frame(); frame(); frame()
blk = WO["blocks"][-1][2]
check(blk == bytes(len(blk)) and "MUTED" in status_line() and toast_with("MUSIC MUTED"), "M: muted (silent blocks, MUTED on the status line)")
frame([ord('M')]); frame()
frame([0xBC]); frame()
for _ in range(8): frame()
blk = WO["blocks"][-1][2]
ls = [struct.unpack_from("<h", blk, 4 * i)[0] for i in range(50)]
check(toast_with("MUSIC VOLUME 90%") and ls[0] != 0 and all(abs((ls[i] - ls[0]) - i * 230 / 256) <= 1.5 for i in range(1, 50)),
      "M again + , : sound back at 90%% (samples x 230 / 256)")
frame([0x20]); frame()
off_before = mus_line()
frame([0xDB]); frame()
check(toast_with("MUSIC START") and mus_line() != off_before, "[ moves the music start: %s" % toast_with("MUSIC START"))
frame([0x28]); frame()
check(labels() and status_line() and not mus_line(), "Down: SUB 1 track after MUSIC")
frame([0x26]); frame()
frame([0x77]); frame()
MP7 = newest_prj(); raw7 = bytes(FS[("docs", MP7)])
tail = raw7[-276:-4]
on7, nm7, off7, vol7 = struct.unpack_from("<I", tail, 0)[0], tail[4:264].split(b"\0")[0], struct.unpack_from("<i", tail, 264)[0], struct.unpack_from("<i", tail, 268)[0]
check(struct.unpack_from("<I", raw7, 4)[0] == 9 and on7 == 1 and nm7 == b"song.mp3" and vol7 == 90 and b"\xff\xfb\x90\x00" not in raw7,
      "F8: project v7 with the music name, start %d ms, volume %d%% - no mp3 data" % (off7, vol7))
exit_ed()
if status_line(): exit_ed()
song = FS.pop(("docs", "song.mp3"))
open_found(MP7)
for _ in range(4):
    if "MUSIC: " in (mus_line() or ""): break
    frame([0x28]); frame()
check(toast_with("MUSIC FILE NOT FOUND: song.mp3") and "MUSIC" in labels() and "FILE NOT LOADED" in mus_line(),
      "project with a missing .mp3: message, MUSIC track kept (%s)" % mus_line())
frame([0x20]); frame(); frame()
nw = WO.get("writes", 0); frame(); frame()
check(WO.get("writes", 0) == nw, "missing .mp3: no sound")
frame([0x20]); frame()
frame([0x77]); frame()
tail = bytes(FS[("docs", newest_prj())])[-276:-4]
check(struct.unpack_from("<I", tail, 0)[0] == 1 and tail[4:264].split(b"\0")[0] == b"song.mp3" and struct.unpack_from("<i", tail, 264)[0] == off7,
      "saving again keeps the missing music's name and start")
exit_ed()
if status_line(): exit_ed()
FS[("docs", "song.mp3")] = song
opens = WO.get("opens", 0); nw = WO.get("writes", 0)
frame([0x75]); frame(); frame([0x28]); frame(); frame([0x0D]); frame(); find_pick(MP7)
for _ in range(30): frame()
check(rd8(MODE) == 1 and WO.get("writes", 0) == nw, "F6 PLAY of the .prj: no music")
frame([0x75]); frame()
for _ in range(5): frame()
open_found(MP7)
for _ in range(4):
    if "MUSIC: " in (mus_line() or ""): break
    frame([0x28]); frame()
check("LENGTH 00:15.67" in mus_line() and "VOLUME 90%" in mus_line(), "reopened in the editor: the music again (%s)" % mus_line())
frame([ord('K')]); frame()
check(any(t == "CHANGE MUSIC - SELECT AN .mp3 FILE" for t in state["text"]), "K on the MUSIC track: the .mp3 list")
pick_rep("mono48.mp3")
check(toast_with("MUSIC CHANGED - mono48.mp3") and "VOLUME 90%" in mus_line() and "LENGTH 00:01.44" in mus_line(),
      "mono 48 kHz song: changed, volume kept (%s)" % mus_line())
PCM2 = pcm_alloc(60 * 1152)
frame([0x24]); frame()
frame([0x20])
for _ in range(10): frame()
fb = WO["blocks"][-1][2]
check(WO.get("fmt") == (1, 2, 48000, 192000, 4, 16, 0) and all(fb[4 * i:4 * i + 2] == fb[4 * i + 2:4 * i + 4] for i in range(200)),
      "mono 48 kHz: output 48 kHz, both channels the same")
frame([0x20]); frame()
for vec in [v for v in (os.environ.get("EMU_MP3VEC") or "").split(";") if v]:   # optional: real mp3 + reference .pcm
    data = open(vec, "rb").read(); ref = open(vec[:-4] + ".pcm", "rb").read()
    FS[("docs", "vec.mp3")] = bytearray(data); touch(("docs", "vec.mp3"))
    frame([ord('K')]); frame(); pick_rep("vec.mp3")
    a, sz = ALLOCS[-1]; got = bytes(uc.mem_read(a, sz))
    rs = struct.unpack("<%dh" % (len(ref) // 2), ref); gs = struct.unpack("<%dh" % (sz // 2), got)
    ch = 2 if len(gs) == len(rs) else 1
    gl = gs if ch == 2 else gs[0::2]
    n = min(len(gl), len(rs)); md = max(abs(gl[i] - rs[i]) for i in range(n)) if n else -1
    extra = len(gl) - len(rs)                              # the reference may end up to one frame earlier
    check(n == len(rs) and md <= 1 and 0 <= extra <= 1152 * ch,
          "decoder vs reference %s: %d samples (ref %d), max diff %d" % (os.path.basename(vec), len(gl), len(rs), md))
    FS.pop(("docs", "vec.mp3"))
frame([0x2E]); frame()
check(toast_with("DEL AGAIN: REMOVE THE MUSIC") and "MUSIC" in labels(), "DEL once: asks again")
frame([0x2E]); frame()
check(toast_with("MUSIC REMOVED") and labels() == ["CAMERA", "WEATHER", "TIME", "SUB 1"], "DEL again: MUSIC track gone %s" % labels())
exit_ed()
if status_line(): exit_ed()
for k in [k for k in FS if k[0] == "docs" and k[1].endswith(".mp3")]: FS.pop(k)

# ---------------- CUSTOM curves (V graph, B, Ctrl+C / Ctrl+V, project v8) ----------
def bz(a, b, s): r = 1 - s; return 3 * r * r * s * a + 3 * r * s * s * b + s ** 3
def cvy(c, x):                                             # same as curve_y
    if x <= 0: return 0.0
    if x >= 1: return 1.0
    lo, hi = 0.0, 1.0
    for _ in range(24):
        s = 0.5 * (lo + hi)
        if bz(c[0], c[2], s) < x: lo = s
        else: hi = s
    return bz(c[1], c[3], 0.5 * (lo + hi))
P_LIN, P_IN, P_OUT, P_BACK = (1 / 3, 1 / 3, 2 / 3, 2 / 3), (1 / 3, 0, 2 / 3, 1 / 3), (1 / 3, 2 / 3, 2 / 3, 1), (0.34, 1.5, 0.64, 1)
for _ in range(10): frame()
open_from_menu(0, "replay.rep")
frame([0x09]); frame()
CK = []
for k in range(3):
    if k:
        for _ in range(2): frame([0x10, 0x27]); frame([0x10])
        for _ in range(20): frame([ord('D')])
    frame([ord('K')]); frame(); CK.append(campos())
frame([0x09]); frame()
check("KEYFRAMES 3" in hudline("KEYFRAMES") and shown() == 120, "curves: 3 camera keys at 1 / 61 / 121 (%s)" % hudline("KEYFRAMES"))
def cvtexts(): return [t for t in state["text"] if t.startswith("CURVE  ")]
def prog(k, fr):                                           # progress along key k -> k + 1 at frame fr (graph open: , / .)
    fw_, bk_ = (0xBE, 0xBC) if "CURVE" in status_line() else (0x27, 0x25)
    while shown() < fr: frame([fw_]); frame()
    while shown() > fr: frame([bk_]); frame()
    d = [b - a for a, b in zip(CK[k], CK[k + 1])]
    q = [c - a for a, c in zip(CK[k], campos())]
    return sum(x * y for x, y in zip(q, d)) / sum(x * x for x in d)
frame([0x24]); frame(); frame([0x21]); frame()
frame([ord('V')]); frame()
check("CURVE" in status_line() and any(t.startswith("CURVE  CAMERA KEY 1 TO 2  FRAME 1 - 61") for t in cvtexts()) and "POSITION: SMOOTH" in state["text"],
      "V: the graph of key 1 > 2 opens, SMOOTH not changed yet %s" % cvtexts())
sp0 = status_line().split("   ")[2]
frame([ord('2')]); frame()
check("CUSTOM" in hudline("KEYFRAMES") and status_line().split("   ")[2] == sp0,
      "graph key 2: EASE IN preset -> CUSTOM, the speed keys are not used (%s)" % sp0)
U = seg_u(15, 0, 60); got = prog(0, 15)
check(abs(got - cvy(P_IN, U)) < 0.01, "CUSTOM EASE IN preset: distance share at frame 16 %.3f (want %.3f)" % (got, cvy(P_IN, U)))
for _ in range(5): frame([0x26]); frame()
frame([0x09]); frame()
for _ in range(2): frame([0x10, 0x25]); frame([0x10])
C1 = (1 / 3, 0.05, 2 / 3 - 0.2, 1 / 3)
got = prog(0, 15)
check(abs(got - cvy(C1, U)) < 0.01 and "CURVE" in status_line(), "arrows / Tab / Shift: points moved, frame 16 %.3f (want %.3f)" % (got, cvy(C1, U)))
check(any(t.startswith("POINT 2   47% TIME  33% DISTANCE") for t in state["text"]), "point readout: %s" % [t for t in state["text"] if t.startswith("POINT")])
# mouse: own cursor from the centre of the plot to point 1, drag it
frame([ord('1')]); frame()
PH, PW = 1080 * 0.44, 1080 * 0.44 * 0.85
def mv(dx, dy, held, inv=0):                              # the game's mouse state: left button byte, deltas (flipped when inverted)
    wr8(0xB73418, 0x80 if held else 0); wr8(0xBA6745, inv)
    fset(0xB73424, dx); fset(0xB73428, -dy if inv else dy)                  # 1 pixel per unit
    frame()
    return fget(0xB73424), fget(0xB73428)
for _ in range(3): frame([0x09]); frame()                  # Tab (4 points): point 1 > 2 .., the drag picks point 1
mz = mv(-PW / 6, PH / 2 / 6, False)
mv(0, 0, True)
mv(PW * 0.1, -PH / 2 * 0.2, True); mv(0, 0, False)
C2 = (1 / 3 + 0.1, 1 / 3 + 0.2, 2 / 3, 2 / 3)
got = prog(0, 15)
check(mz == (0.0, 0.0) and abs(got - cvy(C2, U)) < 0.01,
      "mouse: drag point 1 (+10%% time, +20%%), the mouse is not passed on %s: frame 16 %.3f (want %.3f)" % (mz, got, cvy(C2, U)))
frame([ord('1')]); frame()
mv(-PW * 0.1, PH / 2 * 0.2, False, 1)                     # cursor back onto point 1 (preset 1), with "invert vertically" set
mv(0, 0, True, 1); mv(PW * 0.1, -PH / 2 * 0.2, True, 1); mv(0, 0, False, 1)
got = prog(0, 15); wr8(0xBA6745, 0)
check(abs(got - cvy(C2, U)) < 0.01, "mouse with \"invert vertically\" set: the cursor is not inverted, same drag (%.3f)" % got)
# copy / paste to key 2 (the graph follows the selection)
frame([0x11, ord('C')]); frame([0x11])
check(toast_with("CURVE COPIED"), "Ctrl+C copies the curve")
frame([0x22]); frame()
check(any(t.startswith("CURVE  CAMERA KEY 2 TO 3") for t in cvtexts()), "PgDn: the graph shows key 2 > 3 %s" % cvtexts())
frame([0x11, ord('V')]); pasted = toast_with("CURVE PASTED - KEYFRAME 2: CUSTOM"); frame([0x11])
U2 = seg_u(75, 60, 120); got2 = prog(1, 75)
check(pasted and "CURVE" in status_line() and abs(got2 - cvy(C2, U2)) < 0.01,
      "Ctrl+V pastes it on key 2 (graph stays open): frame 76 %.3f (want %.3f)" % (got2, cvy(C2, U2)))
frame([ord('3')]); frame()
got2 = prog(1, 75)
frame([0x21]); frame(); frame([0x21]); frame(); got = prog(0, 15)
check(abs(got2 - cvy(P_OUT, U2)) < 0.01 and abs(got - cvy(C2, U)) < 0.01, "editing key 2's curve leaves key 1's alone")
frame([ord('6')]); frame()
U7 = seg_u(42, 0, 60); got = prog(0, 42)
check(got > 1.0 and cvy(P_BACK, U7) > 1.0, "overshoot preset: past key 2 at frame 43 (%.3f)" % got)
frame([ord('V')]); frame()
f0 = shown(); frame([0x27]); frame()
check("CURVE" not in status_line() and not cvtexts() and shown() == f0 + 1, "V closes the graph, arrows step frames again")
frame([ord('B')]); frame()
check("CUT" in hudline("KEYFRAMES"), "B on CUSTOM -> CUT")
frame([ord('V')]); frame()
check(toast_with("CUT SEGMENT") and not cvtexts(), "V on a CUT segment: message, no graph")
frame([0x10, ord('B')]); frame([0x10])
got = prog(0, 42)
check("CUSTOM" in hudline("KEYFRAMES") and got > 1.0, "Shift+B back to CUSTOM: its curve kept (%.3f)" % got)
frame([0x22]); frame(); frame([0x22]); frame()
frame([ord('V')]); frame()
check(toast_with("NO SEGMENT TO EDIT"), "V on the last key: no segment")
# weather / time tracks: a time lapse with an EASE IN curve, overshoot clamped
for _ in range(2): frame([0x28]); frame()
frame([0x24]); frame()
wr8(C_H, 12); wr8(C_M, 0); wr16(C_S, 0)
frame([ord('K')]); frame()
for _ in range(2): frame([0x10, 0x27]); frame([0x10])
frame([ord('K')]); frame()
for _ in range(12): frame([0xBE]); frame()
frame([0x21]); frame()
frame([ord('V')]); frame()
check(any(t.startswith("CURVE  TIME KEY 1 TO 2  FRAME 1 - 61  LINEAR (EDIT: CUSTOM)") for t in cvtexts()), "V on the TIME track %s" % cvtexts())
frame([ord('2')]); frame()
for _ in range(30): frame([0xBE]); frame()
Ut = seg_u(30, 0, 60); want = 720 + int(120 * cvy(P_IN, Ut))
check(abs(clk() - want) <= 1, "TIME CUSTOM EASE IN: frame 31 = %s (want ~%s)" % (hm(clk()), hm(want)))
frame([ord('6')]); frame()
mx = 0
for _ in range(30): frame([0xBE]); frame(); mx = max(mx, clk())
check(mx <= 840, "TIME overshoot curve: clamped, never past the next key (%s)" % hm(mx))
frame([0x11, ord('V')]); pasted = toast_with("CURVE PASTED"); frame([0x11])
for _ in range(30): frame([0xBC]); frame()
want = 720 + int(120 * cvy(C2, Ut))
check(pasted and abs(clk() - want) <= 1, "camera curve pasted on the time track: frame 31 = %s (want ~%s)" % (hm(clk()), hm(want)))
frame([ord('V')]); frame()
# save + reopen: v8 with the curves
frame([0x77]); frame()
CP = newest_prj(); raw = bytes(FS[("docs", CP)])
nc = 0
for n in range(1, 6):
    off = len(raw) - 4 - 16 * n
    if struct.unpack_from("<I", raw, off)[0] == n: nc = n; break
cvs = [struct.unpack_from("<4f", raw, len(raw) - 16 * nc + 16 * i) for i in range(nc)]
check(struct.unpack_from("<I", raw, 4)[0] == 9 and nc == 3 and any(abs(c[1] - 1.5) < 1e-6 for c in cvs),
      "F8: project v9 with 3 curves at the end (%s)" % [tuple(round(x, 3) for x in c) for c in cvs])
exit_ed()
if status_line(): exit_ed()
open_found(CP)
frame([0x24]); frame(); frame([0x21]); frame()
for _ in range(42): frame([0x27]); frame()
d = [b - a for a, b in zip(CK[0], CK[1])]; q = [c - a for a, c in zip(CK[0], campos())]
got = sum(x * y for x, y in zip(q, d)) / sum(x * x for x in d)
check("CUSTOM" in hudline("KEYFRAMES") and got > 1.0, "reopened: key 1 CUSTOM with its overshoot curve (%.3f)" % got)
for _ in range(2): frame([0x28]); frame()
frame([0x24]); frame()
for _ in range(30): frame([0x27]); frame()
check(abs(clk() - (720 + int(120 * cvy(C2, Ut)))) <= 1, "reopened: the time curve too (%s)" % hm(clk()))
# a bad curve in the file: cleaned (NaN -> straight line, out of range -> clamped)
bad = bytearray(raw)
struct.pack_into("<4f", bad, len(bad) - 16 * nc, float("nan"), 0.5, 0.5, 0.5)
struct.pack_into("<4f", bad, len(bad) - 16 * nc + 16, 3.0, 9.0, -2.0, -9.0)
FS[("docs", "badcurve.edit.prj")] = bad; touch(("docs", "badcurve.edit.prj"))
exit_ed()
if status_line(): exit_ed()
open_found("badcurve.edit.prj")
check(rd8(MODE) == 1 and status_line(), "a project with bad curve values opens")
frame([0x77]); frame()
raw2 = bytes(FS[("docs", newest_prj())])
c0 = struct.unpack_from("<4f", raw2, len(raw2) - 16 * nc); c1 = struct.unpack_from("<4f", raw2, len(raw2) - 16 * nc + 16)
check(max(abs(a - b) for a, b in zip(c0, P_LIN)) < 1e-6 and c1 == (1.0, 1.5, 0.0, -0.5), "bad curves cleaned: %s %s" % (c0, c1))
exit_ed()
if status_line(): exit_ed()
FS.pop(("docs", "badcurve.edit.prj"))

# ---------------- AUTO interpolation, POSITION / ANGLE graphs, project v9 ----------
DOCS0 = set(FS)                                            # (the files saved here are removed again)
open_from_menu(0, "replay.rep")
frame([0x09]); frame()
AF, AK = [0, 60, 90, 150], []                              # uneven: 60 / 30 / 60 frames, each key turned and moved
for k in range(4):
    if k:
        for _ in range((AF[k] - AF[k - 1]) // 30): frame([0x10, 0x27]); frame([0x10])
        for _ in range((20, 6, 25)[k - 1]): frame([ord("DWD"[k - 1])])
        fset(0xB73424, (60.0, -100.0, 90.0)[k - 1]); frame(); fset(0xB73424, 0.0); frame()
    frame([ord('K')]); frame(); AK.append((campos(), camfwd()))
frame([0x09]); frame()
def yaw(): f = camfwd(); return math.atan2(f[1], f[0])
def wrap(a): return (a + math.pi) % (2 * math.pi) - math.pi
def goto_fr(fr):
    fw_, bk_ = (0xBE, 0xBC) if "CURVE" in status_line() else (0x27, 0x25)
    while shown() < fr: frame([fw_]); frame()
    while shown() > fr: frame([bk_]); frame()
def track(a, b):                                           # camera on frames a .. b
    out = []
    for fr in range(a, b + 1): goto_fr(fr); out.append((campos(), yaw(), camfwd()))
    return out
def same(a, b, what): return max(abs(x - y) for p, q in zip(a, b) for x, y in zip(p[what] if what != 1 else [p[1]], q[what] if what != 1 else [q[1]])) < 1e-4
def kinks(tr, a, keys):                                    # speed change at the keys compared with the largest one elsewhere near
    v = [[(tr[i + 1][0][k] - tr[i][0][k]) / (tpos(a + i + 1) - tpos(a + i)) for k in range(3)] +
         [10 * wrap(tr[i + 1][1] - tr[i][1]) / (tpos(a + i + 1) - tpos(a + i))] for i in range(len(tr) - 1)]
    dv = {a + i + 1: math.dist(v[i], v[i + 1]) for i in range(len(v) - 1)}
    return [dv[k] / max(max(dv[k + j] for j in (-3, -2, 2, 3)), 1e-9) for k in keys]
def sel_key(n):
    frame([0x24]); frame(); frame([0x21]); frame()
    for _ in range(n - 1): frame([0x22]); frame()
def ipname(): return hudline("KEYFRAMES").split("  ON KEYFRAME")[0].split("  ANGLE:")[0].rstrip().split("  ")[-1]
def bkey(name):
    for _ in range(12):
        if ipname() == name: return
        frame([ord('B')]); frame()
sm = track(55, 95)
for n in (1, 2, 3): sel_key(n); bkey("AUTO")
check(ipname() == "AUTO", "B: AUTO after SMOOTH (%s)" % hudline("KEYFRAMES")[-30:])
au = track(0, 150)
ks, ka = kinks(sm, 55, (60, 90)), kinks(au, 0, (60, 90))
check(max(ks) > 1.7 and max(ka) < 1.5, "AUTO: no speed jump at the keys (SMOOTH %s, AUTO %s x the change around)" % ([round(x, 1) for x in ks], [round(x, 1) for x in ka]))
check(all(math.dist(au[f][0], AK[k][0]) < 1e-2 and math.dist(au[f][2], AK[k][1]) < 1e-3 for k, f in enumerate(AF)), "AUTO passes exactly through every key")
ends = [math.dist(au[i][0], au[i + 1][0]) for i in (148, 149)]
check(ends[1] < ends[0] and ends[1] < 0.2 * math.dist(AK[2][0], AK[3][0]) / 60, "AUTO comes to rest on the last key %s" % ends)
# next to LINEAR: the speed of the linear part
sel_key(2); bkey("LINEAR"); mx = track(50, 100)
check(max(kinks(mx, 50, (60, 90))) < 3, "AUTO next to LINEAR: takes over its speed %s" % [round(x, 1) for x in kinks(mx, 50, (60, 90))])
sel_key(2); bkey("AUTO")
# the two graphs
sel_key(2); frame([ord('V')]); frame()
def lab(p): return next((t for t in state["text"] if t.startswith(p)), None)
check(lab("POSITION: ") == "POSITION: AUTO" and lab("ANGLE: ") == "ANGLE: LINKED" and lab("L: LINK"), "V: POSITION and ANGLE graphs (%s / %s)" % (lab("POSITION"), lab("ANGLE")))
bx = [r for r, c in state["rects"] if c == bytes((22, 22, 22, 235))]
check(len(bx) == 2 and bx[0][2] < bx[1][0] and max(r[2] for r in bx) < 1920 * 0.9, "two plots side by side %s" % [tuple(round(v) for v in b) for b in bx])
a0 = track(60, 90)
for _ in range(2): frame([0x09]); frame()                  # Tab x2: the angle graph
frame([ord('4')]); frame()                                  # EASE IN-OUT preset on it
a1 = track(60, 90)
check(lab("POSITION: ") == "POSITION: AUTO" and lab("ANGLE: ") == "ANGLE: CUSTOM" and "AUTO  ANGLE: CUSTOM" in hudline("KEYFRAMES"), "angle graph edited: its own CUSTOM, the position stays AUTO")
check(same(a0, a1, 0) and not same(a0, a1, 1), "editing the angle leaves the position alone")
P_IO = (1 / 3, 0, 2 / 3, 1)
q0, q1 = a1[0][1], a1[-1][1]
gs = [wrap(a1[i][1] - q0) / wrap(q1 - q0) for i in (8, 22)]; wn = [cvy(P_IO, seg_u(60 + i, 60, 90)) for i in (8, 22)]
check(max(abs(g - w) for g, w in zip(gs, wn)) < 0.02, "ANGLE curve = share of the turning %s (want %s)" % (gs, wn))
for _ in range(2): frame([0x09]); frame()                  # Tab: back to position point 1
frame([ord('2')]); frame(); a2 = track(60, 90)
check(lab("POSITION: ") == "POSITION: CUSTOM" and same(a1, a2, 1) and not same(a1, a2, 0), "editing the position leaves the separate angle alone")
frame([0x11, ord('C')]); frame([0x11])
for _ in range(2): frame([0x09]); frame()
frame([0x11, ord('V')]); pasted = toast_with("ANGLE CURVE PASTED - KEYFRAME 2: CUSTOM"); frame([0x11]); frame()
check(pasted, "position curve pasted on the angle graph")
frame([ord('L')]); l1 = toast_with("ANGLE LINKED"); frame(); a3 = track(60, 90)
check(l1 and lab("ANGLE: ") == "ANGLE: LINKED" and same(a2, a3, 0), "L: linked again, the position stays")
frame([ord('L')]); l2 = toast_with("ANGLE SEPARATED"); frame()
check(l2 and lab("ANGLE: ") == "ANGLE: CUSTOM", "L: separated, with the curve it had")
frame([0x09]); frame(); frame([0x09]); frame(); frame([ord('6')]); frame()
gc = [r for r, c in state["rects"] if c[:3] == bytes((255, 160, 75))]
check(len(gc) == 120 and min(r[3] for r in gc) > bx[1][3] + (bx[1][1] - bx[1][3]) * 0.24, "the shared curve is copied on editing: the angle keeps its shape")
# mouse: a point of the angle graph
frame([ord('L')]); frame(); frame([ord('1')]); frame()
frame([ord('V')]); frame(); frame([ord('V')]); frame()     # cursor back in the middle of the POSITION plot
GD = bx[1][0] - bx[0][0]; mv(GD - (bx[0][2] - bx[0][0]) / 6, PH / 2 / 6, False); mv(0, 0, True); mv(PW * 0.1, 0, True); mv(0, 0, False); frame()
check(lab("ANGLE: ") == "ANGLE: CUSTOM" and any(t.startswith("POINT 1   43% TIME  33% ANGLE") for t in state["text"]),
      "mouse: drag a point of the ANGLE graph %s" % [t for t in state["text"] if t.startswith("POINT")])
frame([ord('V')]); frame()
sel_key(3)
while "LOOK AT PLAYER" not in hudline("KEYFRAMES") or "FOLLOW" in hudline("KEYFRAMES"): frame([ord('T')]); frame()
frame([ord('V')]); frame()
check("ROLL / ZOOM ONLY" in (lab("ANGLE: ") or ""), "LOOK key: %s" % lab("ANGLE: "))
frame([ord('V')]); frame()
sel_key(2); frame([ord('V')]); frame(); frame([ord('L')]); frame(); frame([ord('V')]); frame(); bkey("AUTO")
lk = track(85, 95); goto_fr(150); l3 = yaw()
check(max(abs(wrap(lk[i + 1][1] - lk[i][1])) for i in range(10)) < 0.1 and abs(wrap(l3 - math.atan2(AK[3][1][1], AK[3][1][0]))) < 1e-3,
      "AUTO: FREE > LOOK > FREE without a jump of the direction (largest step %.3f rad)" % max(abs(wrap(lk[i + 1][1] - lk[i][1])) for i in range(10)))
sel_key(2); frame([ord('V')]); frame()                     # key 2: position EASE IN, angle EASE IN-OUT again
for _ in range(2): frame([0x09]); frame()
frame([ord('4')]); frame()
for _ in range(2): frame([0x09]); frame()
frame([ord('2')]); frame(); frame([ord('V')]); frame()
# a new key after an AUTO key is AUTO
goto_fr(120); frame([ord('K')]); frame()
check(ipname() == "AUTO", "a new key after an AUTO key: AUTO"); frame([0x2E]); frame()
# save, reopen (v9)
r0 = track(45, 105)
frame([0x77]); frame(); AP = newest_prj(); raw = bytes(FS[("docs", AP)])
ky = [struct.unpack_from("<8B", raw, 292 + 52 * k + 44) for k in range(4)]
check(struct.unpack_from("<I", raw, 4)[0] == 9 and [k[1] for k in ky] == [8, 7, 8, 0] and ky[1][4] == 8 and ky[1][5] and ky[0][4] == ky[2][4] == 0,
      "F8: project v9, key bytes type, cut, target, curve, angle, its curve: %s" % ky)
exit_ed()
if status_line(): exit_ed()
open_found(AP); r1 = track(45, 105)
check(same(r0, r1, 0) and same(r0, r1, 1), "reopened: the same camera on every frame")
exit_ed()
if status_line(): exit_ed()
bad = bytearray(raw); bad[292 + 52 + 48:292 + 52 + 50] = bytes((200, 250)); bad[292 + 48:292 + 50] = bytes((2, 3)); bad[292 + 104 + 48] = 9; bad[292 + 104 + 49] = 99
FS[("docs", "badkeys.edit.prj")] = bad; touch(("docs", "badkeys.edit.prj")); open_found("badkeys.edit.prj")
frame([0x77]); frame(); raw2 = bytes(FS[("docs", newest_prj())]); kz = [struct.unpack_from("<2B", raw2, 292 + 52 * k + 48) for k in range(4)]
check(kz == [(0, 0), (0, 0), (9, 0), (0, 0)], "bad angle bytes in the file: cleaned %s" % kz)
exit_ed()
if status_line(): exit_ed()
v8 = bytearray(raw[:292] + b"".join(raw[292 + 52 * k:292 + 52 * k + 48] for k in range(4)) + raw[292 + 208:]); struct.pack_into("<I", v8, 4, 8)
FS[("docs", "older.edit.prj")] = v8; touch(("docs", "older.edit.prj")); open_found("older.edit.prj"); r2 = track(45, 105)
check("KEYFRAMES 4" in hudline("KEYFRAMES") and same(r0, r2, 0) and not same(r0, r2, 1) and "ANGLE:" not in hudline("KEYFRAMES"), "a v8 file (48-byte keys): opens, angles LINKED")
exit_ed()
if status_line(): exit_ed()
for k in set(FS) - DOCS0: FS.pop(k); FTIME.pop(k, None)

# ---------------- many files: the newest are listed, .rep files never push the .prj out ----------
import time as _time
for _ in range(10): frame()
NOLD = 2100
for _i in range(NOLD):                                     # older than every other file, first by name
    FS[("docs", "aold%04d.rep" % _i)] = bytearray(b"x"); FTIME[("docs", "aold%04d.rep" % _i)] = 1 + _i % 700
def _listed(k): return k[0] == "docs" and k[1].lower().endswith((".rep", ".prj"))
NALL = len([k for k in FS if _listed(k)])
NPRJ = len([k for k in FS if k[0] == "docs" and k[1].lower().endswith(".prj")])
NEWEST = max((k for k in FS if _listed(k)), key=lambda k: FTIME.get(k, 0))[1]
_t0 = _time.time()
frame([0x75]); frame(); frame([0x0D]); frame()
_dt = _time.time() - _t0
names = list_names()
cnt = [t for t in state["text"] if "SHOWING THE NEWEST" in t]
check(names and names[0] == NEWEST and cnt and cnt[0].endswith("SHOWING THE NEWEST 2000 OF %d FILES" % NALL),
      "%d files in the folder: the newest listed first (%s), %s (opened in %.1f s emulated)" % (NALL, names[:1], cnt, _dt))
check("UP/DOWN/PGUP/PGDN SELECT   ENTER OPEN" in state["text"] and any(t.startswith("F FIND   R RENAME") for t in state["text"]),
      "footer: count line, then SELECT + ENTER OPEN, then the other keys")
frame([ord('F')]); frame(); typ(".edit."); frame()
fl = [t for t in state["text"] if t.startswith("FIND: ")]
check(fl and fl[0].endswith("%d / 2000 FILES (THE NEWEST OF %d)" % (NPRJ, NALL)) and NPRJ > 0,
      "FIND .edit.: all %d projects are listed although %d old .rep files fill the rest: %s" % (NPRJ, NOLD, fl))
frame([0x1B]); frame(); frame([0x08]); frame(); frame([0x75]); frame()
for _i in range(NOLD): FS.pop(("docs", "aold%04d.rep" % _i)); FTIME.pop(("docs", "aold%04d.rep" % _i), None)
frame([0x75]); frame(); frame([0x0D]); frame()
check(not [t for t in state["text"] if "SHOWING THE NEWEST" in t], "fewer files again: no 'SHOWING THE NEWEST' line")
frame([0x08]); frame(); frame([0x75]); frame()

# ---------------- jumps and entities: the recording uses pool indices again -------------------
# (a car, deleted, later a train with its index: a jump over the DELETED packet put the TRAIN
#  packet into the car -> crash at 0x4FA5E1). Every kind of jump, without and with a sub.
wr32(ENT_VT, ENT_DELETE)
old_pools = [bytes(uc.mem_read(p, 8)) for p in (VEHPOOL, PEDPOOL)]
wr32(VEHPOOL, VOBJ); wr32(PEDPOOL, POBJ)
for with_sub in (0, 1):
    ENT["on"] = False; ent_reset(); ENT.update(bad=[], dels=0)
    for _ in range(5): frame()
    ENT["on"] = True
    open_from_menu(0, "replay.rep")
    if with_sub: frame([ord('N')]); frame(); pick_rep("old.rep")
    leaks = 0
    for k in [0x23, 0x24, 0x23, 0x24] + [0x23] + [0x25] * 12 + [0x24] + [0x27] * 12:     # End / Home / Left / Right
        frame([k]); frame(); leaks += bool(ENT["leak"])
        if k in (0x25, 0x27):                                                              # Shift: 30 frames
            for _ in range(3): frame([0x10, k]); frame(); leaks += bool(ENT["leak"])
    check(not ENT["bad"] and not leaks, "jumps%s: no packet goes into another entity, none left over (%d deleted; bad %d %s, left over %d)"
          % (" with SUB 1" if with_sub else "", ENT["dels"], len(ENT["bad"]), sorted(set(map(str, ENT["bad"])))[:6], leaks))
    exit_ed()
    if status_line(): exit_ed()                            # unsaved changes: F6 again
ENT["on"] = False; ent_reset()
for p, b in zip((VEHPOOL, PEDPOOL), old_pools): uc.mem_write(p, b)

# ---------------- game exit with the editor open ---------------------------------
for _ in range(10): frame()
open_from_menu(0, "replay.rep")
frame([ord('N')]); frame(); pick_rep("old.rep")
for _ in range(5): frame([0x27]); frame()
check(rd8(MODE) == 1 and toast_with("SUB 1 ADDED"), "exit test: editor open with SUB 1, playback running")
op = rd8(0x748E6B)
tgt = (0x748E6B + 5 + struct.unpack("<i", bytes(uc.mem_read(0x748E6C, 4)))[0]) & 0xFFFFFFFF
check(op == 0xE8 and tgt >= 0x10000000, "the call to CGame::ShutDown (0x748E6B) goes to the DLL: %08X" % tgt)
ret_call(tgt)
lg = bytes(FS.get(("root", "CLEO\ReplayEditor\ReplayEditor.log"), b"")).decode("latin-1")
check(rd8(MODE) == 0 and "game exit with the editor open" in lg, "game exit: playback finished before the shutdown")
check("trail" not in state, "no printed line ends with a space: %r" % state.get("trail"))
print("playback calls:", state["plays"])
print("RESULT:", "PASS" if not fails else "FAIL %d" % len(fails))
sys.exit(1 if fails else 0)
