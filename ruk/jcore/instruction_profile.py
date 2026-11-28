from bisect import bisect_right
from collections import Counter
from functools import lru_cache
import re

from ruk.jcore.disassembly import Disassembler


REG = re.compile(r'\br(?:1[0-5]|[0-9])\b', re.I)
OPERAND = re.compile(r',\s*(?![^()]*\))')
DISASM = Disassembler()
ALU = frozenset(('add', 'sub', 'and', 'or', 'xor', 'neg', 'not', 'exts.b',
                 'exts.w', 'extu.b', 'extu.w', 'swap.b', 'swap.w', 'xtrct',
                 'shll', 'shlr', 'shll2', 'shlr2', 'shll8', 'shlr8',
                 'shll16', 'shlr16', 'shal', 'shar', 'shad', 'shld'))
UNARY = frozenset(('neg', 'not', 'exts.b', 'exts.w', 'extu.b', 'extu.w',
                   'swap.b', 'swap.w'))
T_WRITES = frozenset(('shll', 'shlr', 'shal', 'shar'))


def regs(operand):
    return frozenset(REG.findall(operand.lower()))


@lru_cache(maxsize=65536)
def decode(opcode):
    if opcode & 0xfc00 == 0xf800:
        return f'dsp {opcode:04x}', 'DSP', frozenset(), frozenset(), frozenset()
    try:
        fmt, args = DISASM.disasm(opcode, trace_only=True)
        if 'd' in args:
            mnemonic = fmt.split(' ', 1)[0].lower()
            scale = {'mov.w': 2, 'mov.l': 4, 'mova': 4}.get(mnemonic, 1)
            args['d'] *= scale
        text = fmt.format(**args).lower()
    except (IndexError, KeyError, ValueError, TypeError):
        return f'unknown {opcode:04x}', '?', frozenset(), frozenset(), frozenset()
    mnemonic, _, operands = text.partition(' ')
    parts = OPERAND.split(operands) if operands else []
    empty = frozenset()
    reads = regs(operands)
    writes = empty
    late = empty
    if mnemonic in ('mov', 'mov.b', 'mov.w', 'mov.l') and len(parts) == 2:
        src, dst = parts
        if '@' in src and REG.fullmatch(dst):
            writes = regs(dst)
            if src.endswith('+') and not regs(src) & writes:
                writes |= regs(src)
            return text, 'LS', regs(src), writes, regs(dst)
        if '@' in dst:
            writes = regs(dst) if '@-' in dst else empty
            return text, 'LS', reads, writes, empty
        if REG.fullmatch(dst):
            return text, 'MT' if REG.fullmatch(src) else 'EX', regs(src), regs(dst), empty
    if mnemonic == 'mova':
        return text, 'EX', empty, frozenset(('r0',)), empty
    if mnemonic in ALU and parts and REG.fullmatch(parts[-1]):
        writes = regs(parts[-1])
        if mnemonic in UNARY:
            reads = regs(parts[0])
        if mnemonic in T_WRITES:
            writes |= frozenset(('t',))
        return text, 'EX', reads, writes, empty
    if mnemonic.startswith('cmp/') or mnemonic == 'tst':
        return text, 'EX', reads, frozenset(('t',)), empty
    if mnemonic == 'nop':
        return text, 'MT', empty, empty, empty
    if mnemonic in ('bra', 'bsr', 'braf', 'bsrf', 'jmp', 'jsr', 'rts', 'rte',
                    'bt', 'bf', 'bt/s', 'bf/s', 'bt.s', 'bf.s'):
        return text, 'BR', reads, empty, empty
    return text, '?', reads, empty, empty


class InstructionProfile:
    def __init__(self, cpu, symbols, pipeline=False):
        self.cpu = cpu
        self.symbols = sorted((addr, size, name) for name, (addr, size) in symbols.items() if size)
        self.starts = [addr for addr, _, _ in self.symbols]
        self.pipeline = pipeline
        self.fetches = Counter()
        self.groups = Counter()
        self.hazards = Counter()
        self.pairs = Counter()
        self.previous = None
        self.original = None

    def attach(self):
        if self.original is not None:
            raise RuntimeError('Profiler already attached')
        self.original = self.cpu.mem.fetch16
        self.cpu.mem.fetch16 = self.fetch

    def detach(self):
        if self.original is not None:
            self.cpu.mem.fetch16 = self.original
            self.original = None

    def barrier(self):
        self.previous = None

    def fetch(self, pc):
        opcode = self.original(pc)
        self.fetches[pc, opcode] += 1
        if not self.pipeline:
            return opcode
        _, group, reads, writes, late = decode(opcode)
        self.groups[group] += 1
        if self.previous is not None:
            prev_pc, prev_op, prev_group, prev_reads, prev_writes, prev_late = self.previous
            if pc == prev_pc + 2 and group in ('MT', 'EX', 'LS') and prev_group in ('MT', 'EX', 'LS'):
                dependency = prev_late & reads
                if dependency:
                    self.hazards[prev_pc, prev_op, pc, opcode, tuple(sorted(dependency))] += 1
                independent = not (prev_writes & (reads | writes) or prev_reads & writes)
                if independent and (prev_group != group or group == 'MT') and not (prev_group == group == 'LS'):
                    self.pairs[prev_group, group] += 1
        self.previous = (pc, opcode, group, reads, writes, late)
        return opcode

    def symbol(self, pc):
        index = bisect_right(self.starts, pc) - 1
        while index >= 0:
            addr, size, name = self.symbols[index]
            if pc < addr + size:
                return name
            index -= 1
        return '<unknown>'

    def report(self, top=50):
        functions = Counter()
        for (pc, _), count in self.fetches.items():
            functions[self.symbol(pc)] += count
        result = {
            'instruction_fetches': sum(self.fetches.values()),
            'functions': dict(functions.most_common(top)),
            'instructions': [{'pc': hex(pc), 'opcode': f'{op:04x}',
                              'asm': decode(op)[0], 'symbol': self.symbol(pc), 'count': count}
                             for (pc, op), count in self.fetches.most_common(top)]
        }
        if self.pipeline:
            result['pipeline'] = {
                'model': 'SH4-inspired adjacent GPR dependency heuristic, not SH7305 cycle timing',
                'groups': dict(self.groups),
                'adjacent_load_use_hazards': sum(self.hazards.values()),
                'independent_group_pair_candidates': sum(self.pairs.values()),
                'pair_groups': {f'{a}/{b}': n for (a, b), n in self.pairs.items()},
                'hot_load_use': [
                    {'producer': hex(p), 'consumer': hex(c),
                     'producer_asm': decode(po)[0], 'consumer_asm': decode(co)[0],
                     'registers': list(registers), 'symbol': self.symbol(c), 'count': n}
                    for (p, po, c, co, registers), n in self.hazards.most_common(top)
                ]
            }
        return result
