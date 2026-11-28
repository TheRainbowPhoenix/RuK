import io
from contextlib import redirect_stderr
from pathlib import Path
import struct
import tempfile
import unittest

from ruk.exword import EXWord
from ruk.jcore.edl import EDLImage, EDLError, run_edl
from ruk.jcore.edl_hle import EDLServices
from run_edl import run


def fixture():
    base = 0x8c700000
    data = bytearray(0x400)
    strings = b'\0.text\0.edl.reloc\0.rela.text\0.symtab\0.strtab\0.shstrtab\0.edl.gint\0'
    names = {name: strings.index(name.encode() + b'\0') for name in
             ('.text', '.edl.reloc', '.rela.text', '.symtab', '.strtab', '.shstrtab', '.edl.gint')}
    pack = lambda fmt, off, *v: struct.pack_into('>' + fmt, data, off, *v)
    data[:16] = b'\x7fELF\1\2\1' + bytes(9)
    pack('HHIIIIIHHHHHH', 16, 2, 42, 1, base, 52, 0x200, 6, 52, 32, 1, 40, 8, 6)
    pack('8I', 52, 1, 0x80, base, base, 16, 64, 5, 0x80)
    pack('HHHHII', 0x80, 0xe02a, 0x000b, 0x0009, 0x0009, base, 0)
    pack('3I', 0x90, 0x45445231, base, 0xf0000)
    pack('2I', 0x9c, 0x47494e54, 1)
    pack('3I', 0xa4, base + 8, (1 << 8) | 1, 0)
    pack('3I', 0xb0, base + 12, (2 << 8) | 1, 0)
    pack('IIIBBH', 0xd0, 1, base, 6, 0x12, 0, 1)
    pack('IIIBBH', 0xe0, 7, 0, 0, 0x10, 0, 0xfff1)
    symbols = b'\0start\0_pollevent\0'
    data[0xf0:0xf0 + len(symbols)] = symbols
    data[0x110:0x110 + len(strings)] = strings
    sections = [
        (0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
        (names['.text'], 1, 6, base, 0x80, 16, 0, 0, 4, 0),
        (names['.edl.reloc'], 1, 0, 0, 0x90, 12, 0, 0, 4, 0),
        (names['.rela.text'], 4, 0, 0, 0xa4, 24, 4, 1, 4, 12),
        (names['.symtab'], 2, 0, 0, 0xc0, 48, 5, 1, 4, 16),
        (names['.strtab'], 3, 0, 0, 0xf0, len(symbols), 0, 0, 1, 0),
        (names['.shstrtab'], 3, 0, 0, 0x110, len(strings), 0, 0, 1, 0),
        (names['.edl.gint'], 1, 0, 0, 0x9c, 8, 0, 0, 4, 0),
    ]
    for i, section in enumerate(sections):
        pack('10I', 0x200 + 40 * i, *section)
    return bytes(data)


class EDLTests(unittest.TestCase):
    def test_relocation(self):
        image = EDLImage(fixture())
        entry, data = image.relocated(0x8c800000, 0x8c8f0000,
                                      lambda name: 0x74002000 if name == '_pollevent' else 0)
        self.assertEqual(entry, 0x8c800000)
        self.assertEqual(struct.unpack_from('>II', data, 8), (0x8c800000, 0x74002000))
        self.assertEqual(data[16:64], bytes(48))

    def test_reject_invalid(self):
        data = bytearray(fixture())
        struct.pack_into('>I', data, 52 + 16, 0xffffffff)
        with self.assertRaises(EDLError):
            EDLImage(bytes(data))

    def test_machine_and_execution(self):
        machine = EXWord()
        cpu = machine.cpu
        cpu.mem.write32(0x74000000, 0x80335b78)
        self.assertEqual(cpu.mem.read32(0x8c1d0000), 0x80335b78)
        cpu.mem.write32(0xac800000, 0x12345678)
        self.assertEqual(cpu.mem.read32(0x8c800000), 0x12345678)
        with tempfile.TemporaryDirectory() as root:
            edl = Path(root) / 'test.edl'
            edl.write_bytes(fixture())
            services = EDLServices(machine, root, edl, 'HELLO.JS', output=io.StringIO())
            symbols = run_edl(machine, edl, services)
            self.assertEqual(cpu.regs[4], services.API)
            self.assertEqual(cpu.mem.read32(services.API + 8), 156)
            self.assertEqual(cpu.mem.read32(services.API + 92), 0x53484c31)
            self.assertEqual(cpu.mem.read32(services.API + 20), 0x80335b78)
            self.assertEqual(run(machine, services, symbols, 100)[0], 42)
            cpu.pc = services.resolve('_pollevent')
            cpu.regs['pr'] = services.RETURN
            services.events.append(bytes.fromhex('1234011500010002'))
            self.assertTrue(services.dispatch())
            self.assertEqual(cpu.regs[0], 0x12340115)
            self.assertEqual(cpu.regs[1], 0x00010002)


    def test_watched_delay_slot_fault(self):
        machine = EXWord()
        with tempfile.TemporaryDirectory() as root:
            edl = Path(root) / 'test.edl'
            data = bytearray(fixture())
            struct.pack_into('>HH', data, 0x82, 0x000b, 0x6012)
            edl.write_bytes(data)
            services = EDLServices(machine, root, edl, output=io.StringIO())
            symbols = run_edl(machine, edl, services)
            machine.cpu.regs[1] = 0x10200000
            with redirect_stderr(io.StringIO()), self.assertRaises(RuntimeError):
                run(machine, services, symbols, 100, watch_addresses=(0x10200000,))
            self.assertEqual(services.memory_trace.watch_hits['0x10200000'], 1)
            self.assertEqual(machine.cpu.tea, 0x10200000)

    def test_scheduled_key_events(self):
        machine = EXWord()
        with tempfile.TemporaryDirectory() as root:
            services = EDLServices(machine, root, 'test.edl', output=io.StringIO())
            services.schedule_event(1, 1, key=0x74, time=1)
            services.schedule_event(3, 2, key=0x74, time=2)
            self.assertEqual(services.poll_event(False), (0x00010174, 0))
            self.assertIn(0x74, services.held_keys)
            self.assertEqual(services.poll_event(False), (0, 0))
            self.assertEqual(services.poll_event(False), (0x00020274, 0))
            self.assertNotIn(0x74, services.held_keys)


if __name__ == '__main__':
    unittest.main()
