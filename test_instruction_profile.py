import unittest
from types import SimpleNamespace

from ruk.jcore.instruction_profile import InstructionProfile, decode


class InstructionProfileTests(unittest.TestCase):
    def test_load_and_displacement(self):
        self.assertEqual(decode(0x5284)[0], 'mov.l @(0x10, r8), r2')
        _, group, reads, writes, late = decode(0x6042)
        self.assertEqual(group, 'LS')
        self.assertEqual(reads, {'r4'})
        self.assertEqual(writes, {'r0'})
        self.assertEqual(late, {'r0'})

    def test_dynamic_load_use(self):
        instructions = {0x100: 0x6042, 0x102: 0x320c, 0x104: 0x6323}
        mem = SimpleNamespace(fetch16=instructions.__getitem__)
        cpu = SimpleNamespace(mem=mem)
        profile = InstructionProfile(cpu, {'kernel': (0x100, 6)}, pipeline=True)
        profile.attach()
        for pc in (0x100, 0x102, 0x104):
            mem.fetch16(pc)
        profile.barrier()
        mem.fetch16(0x100)
        profile.detach()
        report = profile.report()
        self.assertEqual(report['instruction_fetches'], 4)
        self.assertEqual(report['functions'], {'kernel': 4})
        self.assertEqual(report['pipeline']['adjacent_load_use_hazards'], 1)
        self.assertEqual(report['pipeline']['hot_load_use'][0]['registers'], ['r0'])
        self.assertEqual(mem.fetch16(0x100), 0x6042)

    def test_discontinuous_fetch_not_a_pair(self):
        instructions = {0x100: 0x6042, 0x200: 0x320c}
        mem = SimpleNamespace(fetch16=instructions.__getitem__)
        profile = InstructionProfile(SimpleNamespace(mem=mem), {}, pipeline=True)
        profile.attach()
        mem.fetch16(0x100)
        mem.fetch16(0x200)
        profile.detach()
        self.assertEqual(profile.report()['pipeline']['adjacent_load_use_hazards'], 0)


if __name__ == '__main__':
    unittest.main()
