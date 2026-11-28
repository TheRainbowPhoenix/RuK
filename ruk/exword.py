from ruk.jcore.cpu import CPU
from ruk.jcore.memory import Memory, MemoryMap
from ruk.jcore.mmu import Entry, MMU


class EXWord:
    width = 528
    height = 320
    arena_start = 0x8c800000
    arena_end = 0x8c8f0000
    stack_start = 0x8c8f8000
    stack_end = 0x8c900000
    host_base = 0x74000000
    host_physical = 0x0c1d0000

    def __init__(self, rom=None, ram=None, rs=None, il=None, debug=True):
        self.mem = MemoryMap()
        self.ram = self._region(0x8c000000, 0x1000000, ram, 'SDRAM')
        self.mem.add(0xac000000, self.ram, name='SDRAM P2', perms='RWX')
        self.rom = self._region(0x80000000, 0x2000000, rom, 'ROM', 'RX')
        self.mem.add(0xa0000000, self.rom, name='ROM P2', perms='RX')
        self.rs = self._region(0xf8000000, 0x10000, rs, 'RS')
        self.il = self._region(0xe5200000, 0x4000, il, 'ILRAM')
        self.cpu = CPU(self.mem, start_pc=self.arena_start, debug=debug)
        self.cpu.strict_execution = True
        self.cpu.mmu = MMU(self.cpu, self.mem)
        self.cpu.mem = self.cpu.mmu
        self.cpu.regs['sr'] = 0x400000f0
        self.cpu.regs[15] = self.stack_end
        self.cpu.regs['vbr'] = 0xe5200000
        self.configure_mmu()

    def _region(self, address, size, contents, name, perms='RWX'):
        memory = Memory(size)
        if contents is not None:
            if len(contents) != size:
                raise ValueError(f'{name}: expected {size:#x} bytes, got {len(contents):#x}')
            memory.write_bin(0, contents)
        self.mem.add(address, memory, name=name, perms=perms)
        return memory

    def configure_mmu(self):
        mmu = self.cpu.mmu
        mmu.pteh = 0
        mmu.mmucr = 1 | (56 << 18)
        for i in range(8):
            mmu.utlb[56 + i] = Entry(self.host_base + i * 4096, 0,
                                     (self.host_physical + i * 4096) | 0x17c)
