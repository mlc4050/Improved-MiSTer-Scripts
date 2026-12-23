#!/usr/bin/env python3
"""Map a connected gamepad over SSH using Main_MiSTer's global v4 input format."""
import argparse
from contextlib import ExitStack
import errno
import glob
import os
from pathlib import Path
import select
import shutil
import signal
import struct
import sys
import tempfile
import time

VERSION = 3
CONFIG = Path("/media/fat/config")
EVENT = struct.Struct("@llHHi")  # native Linux input_event, including ARM32 timeval
EMU = 0x300
INVERT, ANALOG, TRIGGER, CENTERED, NEGATIVE = (1 << i for i in range(16, 21))
NAMES = ("Right Left Down Up A B X Y L R Select Start").split() + [
    "Mouse right", "Mouse left", "Mouse down", "Mouse up", "Mouse button L",
    "Mouse button R", "Mouse middle", "Mouse emulation toggle", "Keyboard toggle",
    "Menu / OSD", "Menu second", "Menu OK",
    "Left stick RIGHT", "Left stick DOWN", "Right stick RIGHT", "Right stick DOWN",
    "Primary X", "Primary Y", "Mouse X", "Mouse Y", "L2", "R2", "L3", "R3",
    "Trigger L", "Trigger R", "Menu Back"]
# Logical slot 38 is the upper half of SYS_BTN_MENU_FUNC.
STICKS = list(range(24, 28))
MOUSE = list(range(12, 20))


MAP = struct.Struct("<38I")


def decode(data):
    tail = data[MAP.size:]
    if len(data) < MAP.size or (tail and (len(tail), tail[:4]) not in
                                ((20, b"RDX1"), (24, b"RDX2"))):
        raise ValueError("Unrecognized mapping layout. Refusing to overwrite it.")
    words = list(MAP.unpack_from(data))
    words.append(words[23] >> 16)
    words[23] &= 65535
    return words, tail


def encode(words, tail):
    out = words[:38]
    out[23] |= words[38] << 16
    return MAP.pack(*out) + tail


def describe(code):
    if not code:
        return "-"
    if code >= EMU:
        return "axis %d%s" % ((code-EMU)//2, "+" if code & 1 else "-")
    return "key %d" % code


def label(w, i):
    if i == 21:
        if w[i] & 65535 == 65535:
            return "hold %s (%g s)" % (describe(w[22]), (w[i] >> 16)/10 or 1)
        if w[22] and w[22] != w[i]:
            return describe(w[i]) + " + " + describe(w[22])
    if i in STICKS and w[i]:
        return "axis %d%s" % (w[i] & 65535, "-" if w[i] & INVERT else "+")
    if i in (23, 38) and not w[i]:
        return "default " + ("A" if i == 23 else "B")
    return describe(w[i])


def assign(w, i, codes, axes, hold=False):
    c = codes[0]
    axis = (c - EMU)//2
    if i == 21:
        w[21:23] = [65535 if hold else c, codes[-1]]
    elif i in STICKS:
        old = w[i]
        w[i] = (ANALOG | axis | (0 if c & 1 else INVERT)) if c else 0
        primary = 28 + i % 2
        if w[primary] == old or not w[primary]:
            w[primary] = w[i] or w[24+i%2] or w[26+i%2]
    else:
        w[i] = c
        if i in (32, 33):
            flag = 0
            if axis >= 0:
                rest, lo, hi = axes[axis]
                flag = ANALOG | TRIGGER | axis
                if abs(2*rest-lo-hi) <= (hi-lo)/2:
                    flag |= CENTERED
                if not c & 1:
                    flag |= NEGATIVE
            w[i+4] = flag
        if 12 <= i <= 15:
            pos = i & ~1
            a, b = w[pos:pos+2]
            w[30+(pos-12)//2] = (ANALOG | ((b-EMU)//2)
                                 if b >= EMU and not b & 1 and a == b+1 else 0)


def query(fd, number, size):
    import fcntl
    return fcntl.ioctl(fd, 0x80004500 | (size << 16) | number, bytes(size))


def devices():
    for path in sorted(glob.glob("/dev/input/event[0-9]*")):
        try:
            with open(path, "rb", buffering=0) as dev:
                fd = dev.fileno()
                keys = int.from_bytes(query(fd, 0x21, 96), "little")
                # BTN_0..9, joystick/gamepad, D-pad and trigger happy buttons.
                if not any((keys >> start) & ((1 << size)-1)
                           for start, size in [(256, 10), (288, 32), (544, 4), (704, 40)]):
                    continue
                _, vid, pid, _ = struct.unpack("HHHH", query(fd, 2, 8))
                name = query(fd, 6, 128).split(b"\0")[0]
                try:
                    uid = query(fd, 8, 32).split(b"\0")[0]
                except OSError as exc:
                    if exc.errno != errno.ENOENT:
                        raise
                    uid = b""
                ident = "%04x_%04x" % (vid, pid)
                if uid and (vid == 0x2341 or (vid == 0x16c0 and pid >> 8 == 4)
                            or ident in ("16d0_127e", "16d0_1460", "1209_595a", "303a_83f7")):
                    ident += "_" + uid.decode(errors="replace").translate(str.maketrans("/ *:", "____"))
                elif ident in ("1209_face", "1209_faca"):
                    ident += "_%d" % sum(name)
                yield path, name.decode(errors="replace"), ident
        except OSError as e:
            print(path, e)


def axis_info(fd):
    bits = int.from_bytes(query(fd, 0x23, 8), "little")
    axes = {}
    for i in range(64):
        if bits & (1 << i):
            rest, lo, hi = struct.unpack("6i", query(fd, 0x40+i, 24))[:3]
            if hi > lo:
                axes[i] = (rest, lo, hi)
    return axes


def rescan():
    # Main watches IN_CREATE/IN_DELETE and closes/reopens all event nodes.
    with tempfile.NamedTemporaryFile(dir="/dev/input", prefix=".mapper-"):
        pass


def grab_many(fds):
    import fcntl
    pending = set(fds)
    for attempt in range(6):
        if attempt:
            rescan()
        deadline = time.monotonic() + (0.12 if attempt else 0)
        while pending:
            for fd in tuple(pending):
                try:
                    fcntl.ioctl(fd, 0x40044590, 1)  # EVIOCGRAB
                    pending.remove(fd)
                except OSError as exc:
                    if exc.errno != errno.EBUSY:
                        raise
            if not pending or time.monotonic() >= deadline:
                break
            time.sleep(.0005)
        if not pending:
            break
    return pending


def choose_pad(pads, fds, busy):
    # Only mark new presses. Releases, repeats and stick drift cannot steal focus.
    watching = {fd: n for n, fd in enumerate(fds, 1) if fd not in busy}
    width, height = shutil.get_terminal_size()
    inline = sys.stdout.isatty() and len(pads) < height and width >= 20
    print("Tap a button to mark a controller with *. Enter chooses the last marked pad.")
    print("Or type a number and Enter. Type q and Enter to quit.")
    if busy:
        print("! Busy devices need number selection. Avoid pressing buttons on them.")
    for n, (path, name, ident) in enumerate(pads, 1):
        marker = "!" if fds[n-1] in busy else " "
        row = "%s %2d. %s  %s  %s" % (marker, n, path, ident, name)
        print("".join(c if c.isprintable() else "?" for c in row)[:width-1] if inline else row)
    print("Controller: ", end="", flush=True)
    selected = None
    while True:
        ready, _, errors = select.select([sys.stdin] + list(watching), [], list(watching))
        if errors:
            raise ValueError("Controller disconnected. Restart the mapper.")
        latest = None
        for fd in ready:
            if fd == sys.stdin:
                continue
            packet = os.read(fd, EVENT.size * 64)
            if not packet or len(packet) % EVENT.size:
                raise ValueError("Controller disconnected. Restart the mapper.")
            for sec, us, kind, code, value in EVENT.iter_unpack(packet):
                if (kind == 1 and value == 1) or (kind == 3 and 16 <= code <= 23 and value):
                    latest = max(latest or (), (sec, us, watching[fd]))
        if latest and latest[2] != selected:
            new = latest[2]
            if inline:
                # PuTTY saves/restores the cursor, including any typed digits.
                for n, mark in ((selected, " "), (new, "*")):
                    if n:
                        print("\x1b7\x1b[%dA\r%s\x1b8" % (len(pads)+1-n, mark),
                              end="", flush=True)
            else:
                print("\n* %d. %s  %s\nController: " % (new, *pads[new-1][:2]),
                      end="", flush=True)
            selected = new
        if sys.stdin in ready:
            choice = input().strip().lower()
            if choice == "q" or (not choice and selected is None):
                return None
            if not choice:
                return selected-1
            if choice.isdecimal() and 1 <= int(choice) <= len(pads):
                return int(choice)-1
            if inline:
                print("\x1b[1A\r\x1b[2K", end="")
            print("Number or q: ", end="", flush=True)


class Gesture:
    """Collect one full press/release, including simultaneous buttons or axes."""
    def __init__(self, axes):
        self.axes = axes
        self.active = set()
        self.codes = []
        self.start = None

    def feed(self, stamp, kind, code, value):
        if kind == 0 and code == 3:
            raise ValueError("Input events lost. Please retry.")
        if kind == 1 and code and value in (0, 1):
            pressed = value
        elif kind == 3 and code in self.axes:
            rest, lo, hi = self.axes[code]
            delta = value - rest
            base = EMU + 2*code
            if abs(delta) <= (hi-lo)*.15:
                self.active.difference_update((base, base+1))
                return
            if abs(delta) < (hi-lo)*.32:
                return
            code = base + int(delta > 0)
            pressed = True
        else:
            return
        if pressed:
            if self.start is None:
                self.start = stamp
            self.active.add(code)
            if code not in self.codes:
                self.codes.append(code)
        else:
            self.active.discard(code)


def capture(fd, axes, slot):
    gesture = Gesture(axes)
    while True:
        ready = select.select([fd, sys.stdin], [], [fd])
        if ready[2]:
            raise ValueError("Controller disconnected.")
        if sys.stdin in ready[0]:
            cmd = input().strip().lower()
            if cmd in ("", "c", "b", "q", "s"):
                return cmd
            print("Enter skips, c clears, b goes back, s reviews, q cancels.")
            continue
        packet = os.read(fd, EVENT.size * 64)
        if not packet or len(packet) % EVENT.size:
            raise ValueError("Controller disconnected or incomplete input.")
        for sec, usec, kind, code, value in EVENT.iter_unpack(packet):
            stamp = sec + usec / 1e6
            gesture.feed(stamp, kind, code, value)
            if not gesture.codes or gesture.active:
                continue
            codes = gesture.codes
            held = stamp - gesture.start >= 1
            digital = [c for c in codes if c < EMU]
            analog = [c for c in codes if c >= EMU]
            if slot in STICKS:
                analog = [c for c in analog if axes[(c-EMU)//2][2]-axes[(c-EMU)//2][1] > 2]
                if not analog:
                    print("Move a stick or press Enter to skip.")
                    gesture = Gesture(axes)
                    continue
                return [analog[0]], False
            if slot in (32, 33) and analog:
                return [analog[0]], False
            if slot == 21:
                combo = (digital or analog)[:2]
                return combo, held and len(combo) == 1
            return [(digital or analog)[0]], False


def wizard(fd, axes, w, mouse):
    slots = list(range(10)) + [32, 33, 34, 35]
    slots += [10, 11, 21, 23, 38] + STICKS + MOUSE
    print("Press and release each control. Enter keeps the value in brackets.")
    print("Type c to clear, b for previous, s for review or q to cancel, then Enter.")
    pos = slots.index(12) if mouse else 0
    end = len(slots) if mouse else slots.index(12)
    while True:
        while pos < end:
            i = slots[pos]
            if i == 21:
                print("Menu opens the OSD. Tap one button or press two together."
                      " Hold one for 1s to require a hold.")
            print("%2d. %-24s [%s] " % (pos+1, NAMES[i], label(w, i)), end="", flush=True)
            result = capture(fd, axes, i)
            if result == "q":
                return False
            if result == "s":
                break
            if result == "b":
                pos = max(0, pos-1)
                continue
            if result != "":
                codes, hold = ([0], False) if result == "c" else result
                assign(w, i, codes, axes, hold)
                print("->", label(w, i))
            pos += 1
        print("\nReview global mapping")
        for n, i in enumerate(slots, 1):
            print("%2d. %-24s %s" % (n, NAMES[i], label(w, i)))
        seen = {}
        for i in slots[:slots.index(21)]:
            if w[i] in seen:
                print("Shared input:", NAMES[seen[w[i]]], "and", NAMES[i])
            if w[i]:
                seen[w[i]] = i
        if not w[22]:
            print("Warning: no controller Menu / OSD button.")
        cmd = input("Number to redo, m for mouse controls, s to finish, q to cancel: ").strip().lower()
        if cmd == "s":
            return True
        if cmd == "q":
            return False
        if cmd == "m":
            pos, end = slots.index(12), len(slots)
        elif cmd.isdecimal() and 1 <= int(cmd) <= len(slots):
            pos = int(cmd)-1
            end = pos+1


def read_map(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def save(path, data, original):
    path.parent.mkdir(exist_ok=True)
    if read_map(path) != original:
        raise ValueError("Mapping changed during this session. Reload and retry.")
    if original is not None:
        with tempfile.NamedTemporaryFile(dir=str(path.parent), prefix=path.name+".",
                                         suffix=".bak", delete=False) as bak:
            bak.write(original)
            bak.flush()
            os.fsync(bak.fileno())
        print("Backup:", bak.name)
    with tempfile.NamedTemporaryFile(dir=str(path.parent), delete=False) as tmp:
        temp = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            os.replace(str(temp), str(path))
        finally:
            if temp.exists():
                temp.unlink()
    if read_map(path) != data:
        raise OSError("Saved mapping failed verification.")
    print("Saved:", path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="preview without saving a map")
    parser.add_argument("--list", action="store_true", help="list controllers only")
    parser.add_argument("--id", help="override MiSTer mapping ID, e.g. 045e_028e_12345678")
    args = parser.parse_args()
    if not sys.platform.startswith("linux"):
        parser.error("Run on MiSTer Linux via SSH.")
    pads = list(devices())
    print("MiSTer controller mapper v%d" % VERSION)
    if not pads:
        print("No gamepads found. Connect USB or pair Bluetooth first.")
        return
    if args.list:
        for n, (path, name, ident) in enumerate(pads, 1):
            print("%2d. %s  %s  %s" % (n, path, ident, name))
        return
    print("Use at the MiSTer Menu. Input rescans may reset player order.")
    print("Taking temporary control of gamepads. Wait for the list before pressing buttons.")
    try:
        with ExitStack() as stack:
            fds = [stack.enter_context(open(path, "rb", buffering=0)).fileno()
                   for path, _, _ in pads]
            busy = grab_many(fds)
            index = choose_pad(pads, fds, busy)
            if index is None:
                return
            fd = fds[index]
            if fd in busy and grab_many([fd]):
                raise ValueError("Controller busy. Try F9 on a MiSTer keyboard at the Menu, then retry.")
            device, name, ident = pads[index]
            print("Selected %d. %s  %s" % (index+1, device, name))
            if query(fd, 6, 128).split(b"\0")[0].decode(errors="replace") != name:
                raise ValueError("Device changed. Restart the mapper.")
            map_pad(args, fd, ident)
    finally:
        try:
            rescan()
        except OSError:
            print("Reconnect the controller to reload inputs.")


def map_pad(args, fd, ident):
    ident = args.id or ident
    if not ident or any(c in ident for c in "/\\\0") or not ident.isprintable():
        raise ValueError("Invalid controller ID.")
    base = "input_" + ident
    filename = base + "_v4.map"
    target = CONFIG / "inputs" / filename
    print("Global map for all controllers sharing this ID:", target)
    if not args.id:
        for other in target.parent.glob("input_*_v4.map"):
            if other.name.startswith(base + "_") and other != target:
                print("Related map:", other.name)
        print("For controller_unique_mapping or special IDs, use --id with the full mapping ID.")
    original = read_map(target)
    source = original if original is not None else read_map(CONFIG / filename)
    if source is None:
        w, tail = [0]*39, b""
        print("New map. Skipped inputs stay empty. Automatic database assignments will be superseded.")
    else:
        w, tail = decode(source)
        print("Editing saved map. Skipped inputs keep their assignments.")
    if args.dry_run:
        print("Preview only. No mapping files will be written.")
    mode = input("Release all controls, then Enter to map, m for mouse only or q to quit: ").strip().lower()
    if mode not in ("", "m"):
        return
    # Discard identification presses and releases before mapping Right.
    while select.select([fd], [], [], 0)[0]:
        if not os.read(fd, EVENT.size * 64):
            raise ValueError("Controller disconnected.")
    axes = axis_info(fd)
    if not wizard(fd, axes, w, mode == "m"):
        return
    data = encode(w, tail)
    if args.dry_run:
        print("Preview complete (%d bytes)." % len(data))
    elif data == source or not any(data):
        print("No changes to save.")
    elif input("Save %s? [y/N] " % target).strip().lower() in ("y", "yes"):
        save(target, data, original)


def disconnect(*_):
    raise KeyboardInterrupt


if __name__ == "__main__":
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, disconnect)
    try:
        main()
    except (EOFError, KeyboardInterrupt):
        print("\nCancelled.")
    except (OSError, ValueError) as error:
        sys.exit("Mapper: %s" % error)
