"""Build the Replay Editor CLEO mod for GTA San Andreas v1.0 US.

CLEO 4 script: INI options + loads the native module.
  * LOOKAROUND_AUTO_RETURN=0 : replay look-around camera no longer returns to
    the recorded camera 60 frames after the mouse stops (NOP the counter
    decrement 'mov [0x97FAD0], esi' in ProcessLookAroundCam).
  * LOOKAROUND=0             : disable the mouse look-around camera entirely.

Native module native/replayeditor.c -> CLEO/ReplayEditor/ReplayEditor.dll,
loaded by the script (0AA2/0AA4/0AA7 RE_Init): F6 menu (open in editor /
play replay, file list of the user folder), editor, F7 save.

Outputs: <game>/CLEO/ReplayEditor.cs, <game>/CLEO/ReplayEditor.ini (kept if present),
         <game>/CLEO/ReplayEditor/ReplayEditor.dll, README.md, Looks/SUB1..9
         (<game> = GTA_SA_DIR or D:/GTA San Andreas), and the same under dist/CLEO
         (with the default INI) for distribution
"""
import os
import shutil
import subprocess
import sys

from scm import Scm, L, IF

HERE = os.path.dirname(os.path.abspath(__file__))
# the game folder (outputs go to its CLEO folder); GTA_SA_DIR overrides it
GAME_DIR = os.environ.get("GTA_SA_DIR", r"D:\GTA San Andreas")
OUT_CLEO = os.path.join(GAME_DIR, "CLEO")
# the same files for distribution: dist/CLEO/... (copy dist/CLEO into the game folder)
DIST_CLEO = os.path.join(HERE, "dist", "CLEO")

# --- gta_sa.exe v1.0 US patch sites (verified with REA/Ghidra) -------------
LOOK_DEC = 0x45D92C          # 89 35 D0 FA 97 00   mov [0x97FAD0], esi  (counter - 1)
LOOK_DEC_ORIG = (0xFAD03589, 0x0097)
LOOK_JZ = 0x45D76D           # 0F 84 EA 05 00 00   jz end  (if !bAllowLookAroundCam)
LOOK_JZ_ORIG, LOOK_JZ_JMP = 0x840F, 0xE990     # -> 90 E9 (same rel32)
LOAD_NAME_OPND = 0x46039C    # PlayReplayFromHD: 68 <60 9C 85 00> push "replay.rep"
REPLAY_REP = 0x859C60
DLL_REL = "CLEO\\ReplayEditor\\ReplayEditor.dll"
MSVC = r"C:\Program Files (x86)\Microsoft Visual Studio\2019\BuildTools\VC\Tools\MSVC\14.29.30133\bin\Hostx86\x86"

INI_TEXT = """\
; Replay Editor for GTA San Andreas - settings (read when the script starts)
[Playback]
; 0 = once you move the mouse during a replay, the look-around camera stays
;     where you left it (default).
; 1 = original game behaviour: about 2 seconds (60 frames) after the mouse
;     stops, the camera jumps back to the recorded camera.
LOOKAROUND_AUTO_RETURN=0
; 1 = mouse look-around camera during replays (default), 0 = disabled: the
;     replay always shows the recorded (or edited) camera.
LOOKAROUND=1
; 1 = smooth playback in the editor and when playing a .prj (default): the
;     replay runs on real time and is blended between the recorded frames.
; 0 = one recorded frame per game frame (the game's own way).
SMOOTH=1
"""
INI_DISPLAY = """\
[Display]
; size of all Replay Editor texts (menu, help, status, messages) in percent:
; 100 = original size, 90, 80, 70, 60, 50 (default) ... (allowed 40 - 150)
FONT_SCALE=50
"""
INI_KEYS = """\
[Keys]
; keys of the Replay Editor, each one of F4, F5, F6, F7, F8, F9, F10, F11, F12.
; Every key must be different: if the same key is set twice, the menu key only
; shows an error message. An invalid value uses the default.
; MENU    = open / close the menu, exit the editor (default F6)
; SAVE    = save the project being edited (default F7)
; SAVE_AS = save as a new project file (default F8)
MENU=F6
SAVE=F7
SAVE_AS=F8
"""
INI_MUSIC = """\
[Music]
; volume of music added in the editor (U), in percent 0 - 100 (default 80).
; The volume can be changed in the editor on the MUSIC track (, and .) and is
; saved with the project.
VOLUME=80
"""


def build_script():
    s = Scm()
    i, lv, st, t8 = s.i, s.lv, s.s, s.t8
    INI = "CLEO\\ReplayEditor.ini"
    # locals: 1@ auto return, 4@ lookaround, 5@ dll, 6@ RE_Init, 7@ result
    s.op(0x0000)
    s.op(0x03A4, t8("REPEDIT"))
    s.op(0x0006, lv(1), i(0))
    s.op(0x0006, lv(4), i(1))
    s.op(0x0AF0, st(INI), st("Playback"), st("LOOKAROUND_AUTO_RETURN"), lv(1))
    s.op(0x0AF0, st(INI), st("Playback"), st("LOOKAROUND"), lv(4))
    s.op(0x0A8C, i(LOAD_NAME_OPND), i(4), i(REPLAY_REP), i(1))     # clean state

    # look-around auto return
    s.op(0x00D6, IF)
    s.op(0x0039, lv(1), i(0))
    s.op(0x004D, L("keep_return"))
    s.op(0x0A8C, i(LOOK_DEC), i(4), i(0x90909090), i(1))
    s.op(0x0A8C, i(LOOK_DEC + 4), i(2), i(0x9090), i(1))
    s.op(0x0002, L("look_on"))
    s.label("keep_return")
    s.op(0x0A8C, i(LOOK_DEC), i(4), i(LOOK_DEC_ORIG[0]), i(1))
    s.op(0x0A8C, i(LOOK_DEC + 4), i(2), i(LOOK_DEC_ORIG[1]), i(1))
    # look-around on/off
    s.label("look_on")
    s.op(0x00D6, IF)
    s.op(0x0039, lv(4), i(0))
    s.op(0x004D, L("look_enabled"))
    s.op(0x0A8C, i(LOOK_JZ), i(2), i(LOOK_JZ_JMP), i(1))
    s.op(0x0002, L("load_dll"))
    s.label("look_enabled")
    s.op(0x0A8C, i(LOOK_JZ), i(2), i(LOOK_JZ_ORIG), i(1))

    # native editor module
    s.label("load_dll")
    s.op(0x00D6, IF)
    s.op(0x0AA2, st(DLL_REL), lv(5))
    s.op(0x004D, L("loop"))
    s.op(0x00D6, IF)
    s.op(0x0AA4, st("RE_Init"), lv(5), lv(6))
    s.op(0x004D, L("loop"))
    # 0AA5/0AA7 are variadic in CLEO: after the arguments (and the
    # return variable) the handler skips params until a 0x00 type byte and
    # then steps over it, so the argument list must end with a 0 terminator.
    s.op(0x0AA7, lv(6), i(0), i(0), lv(7))
    s.raw(b"\x00")

    # keep the script alive (the DLL does all the work from its hooks)
    s.label("loop")
    s.op(0x0001, i(1000))
    s.op(0x0002, L("loop"))
    return s.build()


def build_native():
    """compile + link into native/obj; returns the built DLL's path"""
    src = os.path.join(HERE, "native", "replayeditor.c")
    obj_dir = os.path.join(HERE, "native", "obj")
    os.makedirs(obj_dir, exist_ok=True)
    obj = os.path.join(obj_dir, "replayeditor.obj")
    built = os.path.join(obj_dir, "ReplayEditor.dll")
    run = lambda args: subprocess.run(args, check=True, cwd=obj_dir)
    run([os.path.join(MSVC, "cl.exe"), "/nologo", "/c", "/O1", "/GS-", "/Zl", "/Oi-", "/W3",
         "/Gs1000000", "/fp:precise", "/Fo" + obj, src])
    # the MUSIC track's mp3 decoder (minimp3): MSVC's own headers for the SSE
    # intrinsics, shim/ for the C library headers (no Windows SDK / CRT)
    mp3_obj = os.path.join(obj_dir, "mp3dec.obj")
    msvc_inc = os.path.normpath(os.path.join(MSVC, "..", "..", "..", "include"))
    run([os.path.join(MSVC, "cl.exe"), "/nologo", "/c", "/O2", "/GS-", "/Zl", "/W3", "/Gs1000000",
         "/fp:precise", "/I" + os.path.join(HERE, "native", "shim"), "/I" + msvc_inc,
         "/Fo" + mp3_obj, os.path.join(HERE, "native", "mp3dec.c")])
    run([os.path.join(MSVC, "link.exe"), "/nologo", "/DLL", "/NODEFAULTLIB", "/SAFESEH:NO",
         "/ENTRY:_DllMainCRTStartup", "/MACHINE:X86", "/OUT:" + built, obj, mp3_obj])
    print("ReplayEditor.dll %d bytes" % os.path.getsize(built))
    return built


def install(out_cleo, built, data, fresh_ini):
    """the mod's files into a CLEO folder: ReplayEditor.cs / .ini, ReplayEditor/ReplayEditor.dll,
    README.md, Looks/SUB1..9; fresh_ini: always write the default INI"""
    out_dir = os.path.join(out_cleo, "ReplayEditor")
    os.makedirs(out_dir, exist_ok=True)
    dll = os.path.join(out_dir, "ReplayEditor.dll")
    try:
        shutil.copyfile(built, dll)
    except PermissionError:
        print("WARNING: %s is in use (game running?) - close the game and run build.py again" % dll)
    shutil.copyfile(os.path.join(HERE, "README.md"), os.path.join(out_dir, "README.md"))
    for k in range(1, 10):                                  # SUB 1 .. SUB 9 looks folders
        os.makedirs(os.path.join(out_dir, "Looks", "SUB%d" % k), exist_ok=True)
    with open(os.path.join(out_cleo, "ReplayEditor.cs"), "wb") as fh:
        fh.write(data)
    ini = os.path.join(out_cleo, "ReplayEditor.ini")
    if fresh_ini or not os.path.exists(ini):
        with open(ini, "w", newline="\r\n") as fh:
            fh.write(INI_TEXT + "\n" + INI_DISPLAY + "\n" + INI_KEYS + "\n" + INI_MUSIC)
    else:                                                               # older INI: add new sections
        old = open(ini, encoding="latin-1").read()
        for name, sec in (("[Display]", INI_DISPLAY), ("[Keys]", INI_KEYS), ("[Music]", INI_MUSIC)):
            if name not in old:
                with open(ini, "a", newline="\r\n") as fh:
                    fh.write("\n" + sec)


def make_zip():
    """<repo>/SA_ReplayEditor_mod_<version>.zip: everything in dist/CLEO (the files and
    the empty Looks/SUBn folders, without the CLEO folder itself); its older versions there are removed"""
    import re, zipfile
    src = open(os.path.join(HERE, "native", "replayeditor.c"), encoding="latin-1").read()
    ver = re.search(r'#define RE_VERSION "([^"]+)"', src).group(1)
    name = "SA_ReplayEditor_mod_%s.zip" % ver
    root = os.path.dirname(HERE)                                   # the repository folder
    for d, pat in ((root, "SA_ReplayEditor_mod_"), (DIST_CLEO, "")):     # older versions (and zips left in dist)
        for f in os.listdir(d):
            if f.lower().endswith(".zip") and f.startswith(pat):
                os.remove(os.path.join(d, f))
    out = os.path.join(root, name)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for root, dirs, fnames in os.walk(DIST_CLEO):
            dirs.sort()
            rel = os.path.relpath(root, DIST_CLEO).replace(os.sep, "/")
            if rel != ".":
                z.write(root, rel + "/")
            for f in sorted(fnames):
                if f.lower().endswith(".zip") or f == ".gitkeep":
                    continue
                z.write(os.path.join(root, f), f if rel == "." else rel + "/" + f)
    return out


def main():
    built = build_native()
    data = build_script()
    install(OUT_CLEO, built, data, "--reset-ini" in sys.argv)      # the game: keeps the user's INI
    install(DIST_CLEO, built, data, True)                          # dist: default INI
    print("ReplayEditor.cs %d bytes" % len(data))
    print("dist: %s" % DIST_CLEO)
    print("zip: %s" % make_zip())


if __name__ == "__main__":
    main()
