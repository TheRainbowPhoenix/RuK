import struct
from pathlib import Path


class EDLError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise EDLError(message)


class EDLImage:
    def __init__(self, data):
        self.data = data
        require(len(data) >= 52 and data[:7] == b'\x7fELF\x01\x02\x01', 'Not big-endian ELF32')
        h = self.unpack('HHIIIIIHHHHHH', 16)
        kind, machine, version, self.entry, phoff, shoff, _, ehsize, phsize, phnum, shsize, shnum, names = h
        require((kind, machine, version, ehsize, phsize, shsize) == (2, 42, 1, 52, 32, 40), 'Unsupported ELF header')
        require(0 < phnum <= 128 and 0 < shnum <= 512 and names < shnum, 'Invalid ELF table counts')
        self.slice(phoff, phnum * 32)
        self.slice(shoff, shnum * 40)
        self.sections = [self.unpack('10I', shoff + i * 40) for i in range(shnum)]
        strings = self.sections[names]
        require(strings[1] == 3, 'Invalid section strings')
        self.names = [self.string(strings, s[0]) for s in self.sections]
        marker = self.section('.edl.reloc')
        require(marker[1] == 1 and not marker[2] & 2 and marker[5] == 12, 'Invalid relocation marker')
        magic, self.base, size = self.unpack('3I', marker[4])
        self.end = self.base + size
        require(magic == 0x45445231 and 0x80000000 <= self.base < self.end <= 0xa0000000, 'Invalid linked arena')
        self.imports = '.edl.gint' in self.names
        if self.imports:
            tag = self.section('.edl.gint')
            require(tag[1] == 1 and not tag[2] & 2 and tag[5] == 8 and
                    self.unpack('2I', tag[4]) == (0x47494e54, 1), 'Invalid Gint marker')
        self.segments = []
        for i in range(phnum):
            p = self.unpack('8I', phoff + i * 32)
            typ, off, addr, _, filesz, memsz, flags, align = p
            require(typ not in (2, 3, 7), 'Unsupported dynamic or TLS segment')
            if typ != 1 or not (filesz or memsz):
                continue
            require(0 <= filesz <= memsz and self.base <= addr < addr + memsz <= self.end, 'Invalid segment range')
            require(align <= 1 or not (align & (align - 1) or (addr - off) & (align - 1)), 'Invalid segment alignment')
            self.slice(off, filesz)
            require(all(addr + memsz <= q[2] or q[2] + q[5] <= addr for q in self.segments), 'Overlapping segments')
            self.segments.append(p)
        require(any(p[6] & 1 and p[2] <= self.entry < p[2] + p[4] for p in self.segments) and
                not self.entry & 1, 'Entry is not file-backed executable code')

    def slice(self, off, size):
        require(0 <= off <= len(self.data) and 0 <= size <= len(self.data) - off, 'ELF range outside file')
        return self.data[off:off + size]

    def unpack(self, fmt, off):
        return struct.unpack('>' + fmt, self.slice(off, struct.calcsize('>' + fmt)))

    def section(self, name):
        require(self.names.count(name) == 1, f'Missing or duplicate {name}')
        return self.sections[self.names.index(name)]

    def string(self, section, offset):
        require(section[1] == 3 and offset < section[5], 'Invalid ELF string offset')
        raw = self.slice(section[4] + offset, section[5] - offset)
        end = raw.find(b'\0')
        require(end >= 0, 'Unterminated ELF string')
        return raw[:end].decode('ascii', errors='replace')

    def file_offset(self, address):
        for p in self.segments:
            if p[2] <= address and address + 4 <= p[2] + p[4]:
                return p[1] + address - p[2]
        raise EDLError(f'Relocation outside file-backed segment: {address:#x}')

    def relocated(self, actual, limit, resolve):
        delta = actual - self.base
        require(0 <= actual < limit <= 0x100000000 and self.end - self.base <= limit - actual, 'Arena too small')
        image = bytearray(self.end - self.base)
        for p in self.segments:
            _, off, addr, _, filesz, _, _, align = p
            require(align <= 1 or not delta & (align - 1), 'Misaligned relocation delta')
            image[addr - self.base:addr - self.base + filesz] = self.slice(off, filesz)
        total = 0
        found = 0
        patches = {}
        for s in self.sections:
            if s[1] not in (4, 9):
                continue
            require(s[7] < len(self.sections), 'Invalid relocation target')
            target = self.sections[s[7]]
            if not target[2] & 2:
                continue
            entsize = 12 if s[1] == 4 else 8
            require(s[9] == entsize and not s[5] % entsize and s[6] < len(self.sections), 'Invalid relocation section')
            self.slice(s[4], s[5])
            syms = self.sections[s[6]]
            require(syms[1] == 2 and syms[9] == 16 and not syms[5] % 16 and syms[6] < len(self.sections), 'Invalid symbol table')
            self.slice(syms[4], syms[5])
            for off in range(s[4], s[4] + s[5], entsize):
                total += 1
                require(total <= 65536, 'Too many relocations')
                addr, info = self.unpack('2I', off)
                kind = info & 255
                if not kind:
                    continue
                found += 1
                require(kind in (1, 2) and not addr & 3 and target[3] <= addr <= target[3] + target[5] - 4, 'Unsupported relocation')
                index = info >> 8
                require(index < syms[5] // 16, 'Invalid relocation symbol')
                name, value, _, _, _, shndx = self.unpack('IIIBBH', syms[4] + index * 16)
                word, = self.unpack('I', self.file_offset(addr))
                binding = 0
                moves = shndx != 0xfff1
                if moves:
                    require(0 < shndx < len(self.sections) and self.sections[shndx][2] & 2 and
                            self.base <= value <= self.end, 'Invalid movable symbol')
                    destination = (word + (addr if kind == 2 else 0)) & 0xffffffff
                    require(self.base <= destination <= self.end, 'Relocation points outside linked arena')
                elif self.imports and value == 0:
                    symbol = self.string(self.sections[syms[6]], name)
                    binding = resolve(symbol)
                    require(0 < binding <= 0xffffffff, f'Unresolved Gint symbol {symbol}')
                adjustment = (delta if moves else 0) if kind == 1 else (0 if moves else -delta)
                patched = (word + binding + adjustment) & 0xffffffff
                require(addr not in patches or patches[addr] == patched, 'Conflicting relocations')
                patches[addr] = patched
        require(found, 'No allocated relocations')
        for addr, word in patches.items():
            struct.pack_into('>I', image, addr - self.base, word)
        return self.entry + delta, image

    def symbols(self, actual):
        result = {}
        for s in self.sections:
            if s[1] != 2 or s[9] != 16 or s[6] >= len(self.sections):
                continue
            for off in range(s[4], s[4] + s[5], 16):
                name, value, size, info, _, shndx = self.unpack('IIIBBH', off)
                if info & 15 == 2 and 0 < shndx < len(self.sections) and self.base <= value < self.end:
                    result[self.string(self.sections[s[6]], name)] = (value + actual - self.base, size)
        return result


def load_edl(machine, path, services):
    image = EDLImage(Path(path).read_bytes())
    entry, data = image.relocated(machine.arena_start, machine.arena_end, services.resolve)
    machine.ram.write_bin(machine.arena_start - 0x8c000000, data)
    return entry, image.symbols(machine.arena_start)


def run_edl(machine, path, services):
    entry, symbols = load_edl(machine, path, services)
    api, return_pc = services.install()
    cpu = machine.cpu
    cpu.regs['sr'] = 0x400000f0
    cpu.regs[4] = api
    cpu.regs[15] = machine.stack_end
    cpu.regs['pr'] = return_pc
    cpu.mem.write32(machine.stack_start, 0x45444c53)
    cpu.pc = entry
    return symbols
