from collections import Counter, deque
from pathlib import Path
import struct
import sys


class EDLServiceError(RuntimeError):
    pass


class EDLServices:
    API = 0x74000100
    STRINGS = 0x74000400
    STUB = 0x74002000
    RETURN = 0x74007ffc
    EDL = ('rect', 'text', 'blit', 'present', 'wait', 'scan', 'metadata',
           'read', 'os_call', 'launch', 'status', 'wait_timeout')
    SHELL = ('console_write', 'read_key', 'resolve_path', 'file_size', 'list_dir',
             'file_write', 'file_delete', 'file_rename', 'file_create', 'tty_size')
    GINT = ('_waitevent', '_keydown', '_clearevents', '_edl_gint_cleanup',
            '_pollevent', '_rtc_get_time', '_edl_native_dgetpixel',
            '_edl_native_dsubimage', '_keypressed', '_rtc_ticks',
            '_cleareventflips', '_keyreleased', '_edl_native_dpixel', '_edl_native_dline',
            '_edl_native_dupdate_rect', '_edl_native_touch_fast',
            '_edl_native_touch_stabilize')

    def __init__(self, machine, root, executable, script=None, args=(), output=None):
        self.machine = machine
        self.cpu = machine.cpu
        self.mem = self.cpu.mem
        self.root = Path(root).resolve(strict=True)
        self.executable = Path(executable)
        self.script = script
        self.args = tuple(args)
        self.output = output or sys.stdout
        self.calls = Counter()
        self.events = deque()
        self.edl_events = deque()
        self.event_plan = {}
        self.event_polls = 0
        self.held_keys = set()
        self.pressed_keys = set()
        self.released_keys = set()
        self.text_log = []
        self.trace = deque(maxlen=64)
        self.addresses = {}
        self.handlers = {}
        self.cursor = self.STRINGS
        self.framebuffer = bytearray(machine.width * machine.height * 2)
        self.present_count = 0
        self.steps = 0
        self.files = {}
        self.next_fd = 3
        for name in self.EDL + self.SHELL + self.GINT + ('dispatcher',):
            self.addresses[name] = self.STUB + 4 * len(self.addresses)
            self.handlers[self.addresses[name]] = name

    def schedule_event(self, poll, kind, key=0, x=0, y=0, time=0):
        if not (poll >= 1 and 0 <= kind <= 7 and 0 <= key <= 255 and
                0 <= x <= 65535 and 0 <= y <= 65535 and 0 <= time <= 65535):
            raise ValueError('Invalid Gint event')
        if poll in self.event_plan:
            raise ValueError('Duplicate event poll')
        self.event_plan[poll] = struct.pack('>HBBHH', time, kind, key, x, y)

    def poll_event(self, blocking):
        self.event_polls += 1
        if self.event_polls in self.event_plan:
            self.events.append(self.event_plan.pop(self.event_polls))
        if not self.events and blocking:
            raise EDLServiceError('Guest is waiting for a Gint event')
        event = self.events.popleft() if self.events else bytes(8)
        kind, key = event[2] & 7, event[3]
        if kind == 1:
            self.held_keys.add(key)
            self.pressed_keys.add(key)
        elif kind == 2:
            self.held_keys.discard(key)
            self.released_keys.add(key)
        return struct.unpack('>II', event)

    def resolve(self, name):
        if name not in self.GINT:
            raise EDLServiceError(f'Unimplemented Gint import: {name}')
        return self.addresses[name]

    def write(self, address, data):
        for i, byte in enumerate(data):
            self.mem.write8(address + i, byte)

    def read(self, address, size):
        if size > 16 * 1024 * 1024:
            raise EDLServiceError('Excessive guest buffer size')
        return bytes(self.mem.read8(address + i) for i in range(size))

    def words(self, address, *values):
        self.write(address, struct.pack('>' + 'I' * len(values), *(v & 0xffffffff for v in values)))

    def cstring(self, address, limit=4096):
        result = bytearray()
        for i in range(limit):
            byte = self.mem.read8(address + i)
            if not byte:
                return result.decode('utf-8', errors='replace')
            result.append(byte)
        raise EDLServiceError(f'Unterminated string at {address:#x}')

    def allocate(self, data):
        address = self.cursor
        self.cursor = (address + len(data) + 3) & ~3
        if self.cursor > self.STUB:
            raise EDLServiceError('EDL host string storage exhausted')
        self.write(address, data)
        return address

    def string(self, value):
        return self.allocate(value.encode('utf-8') + b'\0')

    def native_path(self, value):
        parts = value.replace('\\', '/').split('/')
        if value.startswith(('\\', '/')):
            parts = [p for p in parts if p]
            if not parts or parts.pop(0).lower() != 'drv0':
                raise ValueError('Unknown drive')
            if parts and parts[0].lower() == 'toybox':
                parts.pop(0)
        else:
            parts = [p for p in parts if p]
        if any(p in ('.', '..') for p in parts):
            raise ValueError('Path outside host root')
        target = self.root
        for part in parts:
            candidate = target / part
            if not candidate.exists() and target.is_dir():
                matches = [p for p in target.iterdir() if p.name.casefold() == part.casefold()]
                if len(matches) == 1:
                    candidate = matches[0]
            target = candidate
        target = target.resolve()
        target.relative_to(self.root)
        return target

    def guest_path(self, value):
        path = self.native_path(value)
        relative = str(path.relative_to(self.root)).replace('/', '\\')
        return '\\\\drv0\\toybox' + ('\\' + relative if relative != '.' else '')

    def install(self):
        image_path = self.string('\\\\drv0\\toybox\\' + self.executable.name)
        dispatcher = self.mem.read32(self.machine.host_base)
        if not dispatcher:
            dispatcher = self.addresses['dispatcher']
            self.words(self.machine.host_base, dispatcher)
        else:
            self.handlers[dispatcher] = 'dispatcher'
        for address in self.addresses.values():
            self.mem.write16(address, 0xc3fd)
        self.mem.write16(self.RETURN, 0xc3fd)
        a = self.addresses
        machine = self.machine
        words = [0x45444c31, 1, 92 if self.script is None else 156,
                 machine.width, machine.height, dispatcher, image_path,
                 *(a[n] for n in self.EDL[:10]),
                 machine.arena_start, machine.arena_end, machine.stack_start,
                 machine.stack_end, a['status'], a['wait_timeout']]
        if self.script is not None:
            argv = [self.string(v) for v in ('js', self.script, *self.args)]
            argv_ptr = self.allocate(struct.pack('>' + 'I' * (len(argv) + 1), *argv, 0))
            words += [0x53484c31, 1, argv[0], len(argv), argv_ptr,
                      self.string('\\\\drv0\\toybox'), *(a[n] for n in self.SHELL)]
        self.words(self.API, *words)
        return self.API, self.RETURN

    @staticmethod
    def signed(value):
        return value if value < 0x80000000 else value - 0x100000000

    def arg(self, i):
        if i < 4:
            return self.cpu.regs[4 + i]
        return self.mem.read32(self.cpu.regs[15] + (i - 4) * 4)

    def emit(self, text):
        self.output.write(text)
        self.output.flush()

    def pixel(self, x, y, color=None):
        if not (0 <= x < self.machine.width and 0 <= y < self.machine.height):
            return 0
        offset = (y * self.machine.width + x) * 2
        if color is None:
            return int.from_bytes(self.framebuffer[offset:offset + 2], 'big')
        self.framebuffer[offset:offset + 2] = (color & 65535).to_bytes(2, 'big')

    def line(self, x1, y1, x2, y2, color):
        if color == -1:
            return
        dx, dy = abs(x2 - x1), abs(y2 - y1)
        if max(dx, dy) > 8192:
            raise EDLServiceError('Excessive line length')
        sx, sy = (1 if x2 >= x1 else -1), (1 if y2 >= y1 else -1)
        x, y = x1, y1
        self.pixel(x, y, color)
        if dx >= dy:
            cumul = dx // 2
            for _ in range(1, dx):
                x += sx
                cumul += dy
                if cumul > dx:
                    cumul -= dx
                    y += sy
                self.pixel(x, y, color)
        else:
            cumul = dy // 2
            for _ in range(1, dy):
                y += sy
                cumul += dx
                if cumul > dy:
                    cumul -= dy
                    x += sx
                self.pixel(x, y, color)
        self.pixel(x2, y2, color)

    def rect(self, x, y, w, h, color):
        left, right = max(0, x), min(self.machine.width, x + w)
        top, bottom = max(0, y), min(self.machine.height, y + h)
        if right <= left or bottom <= top:
            return
        row = (color & 65535).to_bytes(2, 'big') * (right - left)
        for line in range(top, bottom):
            start = (line * self.machine.width + left) * 2
            self.framebuffer[start:start + len(row)] = row

    def list_dir(self, path, first, rows, capacity):
        if capacity > 4096:
            raise EDLServiceError('Excessive directory capacity')
        directory = self.native_path(path)
        entries = sorted(directory.iterdir(), key=lambda p: p.name.casefold())
        for i, entry in enumerate(entries[first:first + capacity]):
            name = entry.name.encode('utf-8')[:127]
            self.write(rows + 132 * i, name.ljust(128, b'\0') +
                       struct.pack('>I', int(entry.is_dir())))
        return len(entries)

    def fs_size(self, path):
        return self.native_path(path).stat().st_size

    def os_call(self, selector, a, b, c, d):
        if selector == 0x45444c5a:
            return self.fs_size(self.cstring(a))
        if selector == 0x45444c46:
            return self.list_dir(self.cstring(a), b, c, d)
        if selector == 0x37:
            if b != 1:
                return -1
            handle = self.next_fd
            self.next_fd += 1
            self.files[handle] = [self.native_path(self.cstring(a)).read_bytes(), 0]
            return handle
        if selector == 0x38:
            return 0 if self.files.pop(a, None) is not None else -1
        if selector in (0x3a, 0x3b, 0x3c):
            if a not in self.files:
                return -1
            data, offset = self.files[a]
            if selector == 0x3a:
                return len(data)
            if selector == 0x3b:
                self.files[a][1] = b
                return 0
            chunk = data[offset:offset + c]
            self.write(b, chunk)
            self.files[a][1] += len(chunk)
            return len(chunk)
        if selector in (0x34, 0x35, 0x3d):
            return -1
        raise EDLServiceError(f'Unsupported native syscall {selector:#x}')

    def invoke(self, name):
        a, b, c, d = (self.arg(i) for i in range(4))
        signed = self.signed
        self.calls[name] += 1
        self.trace.append((self.steps, name, a, b, c, d))
        try:
            if name == 'rect':
                self.rect(signed(a), signed(b), signed(c), signed(d), self.arg(4))
            elif name == 'text':
                text = self.cstring(d)
                self.text_log.append(text)
                if self.script is None:
                    self.emit(text + '\n')
            elif name == 'present':
                self.present_count += 1
            elif name == 'blit':
                pixels = self.arg(4)
                if c > 528 or d > 320:
                    raise EDLServiceError('Invalid blit dimensions')
                for y in range(d):
                    for x in range(c):
                        self.pixel(signed(a) + x, signed(b) + y,
                                   self.mem.read16(pixels + (y * c + x) * 2))
            elif name == 'console_write':
                self.emit(self.read(a, b).decode('utf-8', errors='replace'))
                return b
            elif name == 'resolve_path':
                path = self.guest_path(self.cstring(a))
                raw = path.encode('utf-8') + b'\0'
                if len(raw) > 256:
                    return -1
                self.write(b, raw)
            elif name == 'file_size':
                return self.fs_size(self.cstring(a))
            elif name == 'list_dir':
                return self.list_dir(self.cstring(a), b, c, d)
            elif name == 'read':
                with self.native_path(self.cstring(a)).open('rb') as f:
                    f.seek(b)
                    chunk = f.read(d)
                self.write(c, chunk)
                return len(chunk)
            elif name == 'os_call':
                return self.os_call(a, b, c, d, self.arg(4))
            elif name == 'dispatcher':
                return self.os_call(self.cpu.regs[0], a, b, c, d)
            elif name == 'status':
                self.write(a, struct.pack('>HBBBBBb', 2025, 1, 1, 0, 0, 0, 1))
            elif name == '_rtc_get_time':
                self.write(a, struct.pack('>HBBBBBBBx', 2025, 3, 1, 1, 0, 0, 0, 0))
            elif name == '_rtc_ticks':
                return self.steps // 1000
            elif name in ('_pollevent', '_waitevent'):
                return self.poll_event(name == '_waitevent')
            elif name in ('_clearevents', '_cleareventflips'):
                if name == '_clearevents':
                    self.events.clear()
                self.pressed_keys.clear()
                self.released_keys.clear()
            elif name == '_keydown':
                return int(a in self.held_keys)
            elif name == '_keypressed':
                return int(a in self.pressed_keys)
            elif name == '_keyreleased':
                return int(a in self.released_keys)
            elif name == '_edl_gint_cleanup':
                self.held_keys.clear()
            elif name == '_edl_native_dpixel':
                if signed(c) != -1:
                    self.pixel(signed(a), signed(b), signed(c))
            elif name == '_edl_native_dline':
                self.line(signed(a), signed(b), signed(c), signed(d), signed(self.arg(4)))
            elif name == '_edl_native_dupdate_rect':
                self.present_count += 1
            elif name == '_edl_native_touch_fast':
                pass
            elif name == '_edl_native_touch_stabilize':
                self.touch_stabilize_level = signed(a)
            elif name == '_edl_native_dgetpixel':
                return self.pixel(signed(a), signed(b))
            elif name == '_edl_native_dsubimage':
                sx, sy, width, height, flags = signed(d), *(signed(self.arg(i)) for i in range(4, 8))
                iw, ih = self.mem.read16(c + 4), self.mem.read16(c + 6)
                stride, data = self.mem.read32(c + 8), self.mem.read32(c + 12)
                if self.mem.read8(c) != 0 or flags or not (0 <= sx <= sx + width <= iw and 0 <= sy <= sy + height <= ih):
                    raise EDLServiceError('Unsupported image format or bounds')
                for y in range(height):
                    for x in range(width):
                        self.pixel(signed(a) + x, signed(b) + y,
                                   self.mem.read16(data + (sy + y) * stride + (sx + x) * 2))
            elif name in ('wait', 'wait_timeout'):
                if not self.edl_events:
                    if name == 'wait_timeout' and b:
                        self.words(a, 0, 0, 0)
                    else:
                        raise EDLServiceError('Guest is waiting for an EDL event')
                else:
                    self.write(a, self.edl_events.popleft())
            elif name == 'tty_size':
                self.words(a, 66)
                self.words(b, 24)
            elif name in ('scan', 'metadata', 'launch', 'file_write', 'file_delete',
                          'file_rename', 'file_create'):
                return -1
            else:
                raise EDLServiceError(f'Unsupported host service {name}')
        except (OSError, ValueError):
            return -1
        return 0

    def dispatch(self):
        name = self.handlers.get(self.cpu.pc)
        if name is None:
            return False
        result = self.invoke(name)
        if isinstance(result, tuple):
            self.cpu.regs[0], self.cpu.regs[1] = result
        else:
            self.cpu.regs[0] = result & 0xffffffff
        self.cpu.pc = self.cpu.regs['pr']
        return True
