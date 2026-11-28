import argparse
from collections import Counter, deque
import json
from pathlib import Path
import sys

from ruk.exword import EXWord
from ruk.jcore.edl import run_edl
from ruk.jcore.edl_hle import EDLServices
from ruk.jcore.instruction_profile import InstructionProfile


class MemoryTrace:
    def __init__(self, cpu, services, target, watches, limit):
        self.cpu = cpu
        self.services = services
        self.target = target
        self.watches = tuple(watches)
        self.limit = limit
        self.counts = Counter()
        self.watch_hits = Counter({hex(address): 0 for address in watches})
        self.logged = 0
        self.original = cpu.mem._access

    def access(self, address, size, kind, value=None):
        pc = self.cpu.pc
        address &= 0xffffffff
        watched = [w for w in self.watches if address <= w < address + size // 8]
        in_target = self.target and self.target[0] <= pc < self.target[0] + self.target[1]
        if kind == 'fetch' and not watched or not in_target and not watched:
            return self.original(address, size, kind, value)
        if in_target:
            self.counts[kind] += 1
        for w in watched:
            self.watch_hits[hex(w)] += 1
        record = {'event': 'memory', 'step': self.services.steps, 'pc': hex(pc),
                  'address': hex(address), 'bits': size, 'kind': kind}
        try:
            result = self.original(address, size, kind, value)
            record['value'] = hex(value if kind == 'write' else result)
            return result
        except Exception as exc:
            record['error'] = str(exc)
            raise
        finally:
            if watched or self.logged < self.limit or 'error' in record:
                print(json.dumps(record), file=sys.stderr)
                self.logged += 1


def run(machine, services, symbols, max_steps, trace_symbol=None,
        trace_memory=False, watch_addresses=(), trace_limit=128, profile=None):
    cpu = machine.cpu
    recent = deque(maxlen=32)
    target = symbols.get(trace_symbol) if trace_symbol else None
    if trace_symbol and target is None:
        raise ValueError(f'Unknown trace symbol: {trace_symbol}')
    hits = 0
    memory_trace = MemoryTrace(cpu, services, target if trace_memory else None,
                               watch_addresses, trace_limit) if trace_memory or watch_addresses else None
    services.memory_trace = memory_trace
    if memory_trace:
        cpu.mem._access = memory_trace.access
    if profile:
        profile.attach()
    try:
        for step in range(max_steps):
            services.steps = step
            pc = cpu.pc
            if pc == services.RETURN:
                if cpu.mem.read32(machine.stack_start) != 0x45444c53:
                    raise RuntimeError('EDL stack canary corrupted')
                return services.signed(cpu.regs[0]), step, hits
            if cpu.ebreak:
                raise RuntimeError('CPU stopped before EDL return')
            recent.append((pc, cpu.regs[15], cpu.regs['pr']))
            if target and target[0] <= pc < target[0] + target[1]:
                hits += 1
                if hits <= trace_limit:
                    print(json.dumps({'event': 'trace', 'step': step, 'pc': hex(pc),
                                      'regs': [hex(cpu.regs[i]) for i in range(16)]}),
                          file=sys.stderr)
            if services.dispatch():
                if profile:
                    profile.barrier()
            else:
                if not machine.arena_start <= pc < machine.arena_end:
                    raise RuntimeError(f'Unexpected execution outside payload at {pc:#x}')
                if not machine.stack_start < cpu.regs[15] <= machine.stack_end:
                    raise RuntimeError(f'EDL stack outside bounds: {cpu.regs[15]:#x}')
                unknown = len(getattr(cpu, '_warned_unknown', ()))
                cpu.step()
                if len(getattr(cpu, '_warned_unknown', ())) != unknown:
                    raise RuntimeError(f'Unsupported instruction at {pc:#x}')
                if cpu.regs['sr'] & 0x10000000:
                    raise RuntimeError(f'Guest exception: EXPEVT={cpu.expevt:#x}, TEA={cpu.tea:#x}')
        raise RuntimeError(f'Instruction limit reached: {max_steps}')
    except Exception:
        print(json.dumps({'event': 'fault', 'step': services.steps,
                          'pc': hex(cpu.pc), 'tea': hex(cpu.tea), 'expevt': hex(cpu.expevt),
                          'regs': [hex(cpu.regs[i]) for i in range(16)],
                          'recent': [[hex(v) for v in row] for row in recent],
                          'services': list(services.trace)}), file=sys.stderr)
        raise
    finally:
        if profile:
            profile.detach()
        if memory_trace:
            cpu.mem._access = memory_trace.original


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('edl', type=Path)
    parser.add_argument('--root', type=Path)
    parser.add_argument('--script')
    parser.add_argument('--arg', action='append', default=[])
    parser.add_argument('--rom', type=Path)
    parser.add_argument('--ram', type=Path)
    parser.add_argument('--rs', type=Path)
    parser.add_argument('--il', type=Path)
    parser.add_argument('--max-steps', type=int, default=100_000_000)
    parser.add_argument('--trace-symbol')
    parser.add_argument('--trace-memory', action='store_true')
    parser.add_argument('--watch-address', type=lambda x: int(x, 0), action='append', default=[])
    parser.add_argument('--trace-limit', type=int, default=128)
    parser.add_argument('--framebuffer', type=Path)
    parser.add_argument('--profile', type=Path)
    parser.add_argument('--pipeline', action='store_true')
    parser.add_argument('--profile-top', type=int, default=50)
    parser.add_argument('--events', type=Path)
    parser.add_argument('--edl-key', type=int, action='append', default=[])
    args = parser.parse_args()
    if args.pipeline and not args.profile:
        parser.error('--pipeline requires --profile')
    if args.max_steps <= 0 or args.trace_limit < 0 or args.profile_top <= 0:
        parser.error('Invalid instruction or trace limit')
    if args.trace_memory and not args.trace_symbol:
        parser.error('--trace-memory requires --trace-symbol')
    if any(not 0 <= address <= 0xffffffff for address in args.watch_address):
        parser.error('Watch address outside 32-bit range')
    machine = EXWord(**{k: getattr(args, k).read_bytes() if getattr(args, k) else None
                        for k in ('rom', 'ram', 'rs', 'il')})
    services = EDLServices(machine, args.root or args.edl.parent, args.edl, args.script, args.arg)
    if args.events:
        for event in json.loads(args.events.read_text()):
            services.schedule_event(**event)
    for key in args.edl_key:
        services.edl_events.append(key.to_bytes(4, 'big') + bytes(8))
    symbols = run_edl(machine, args.edl, services)
    profile = InstructionProfile(machine.cpu, symbols, args.pipeline) if args.profile else None
    try:
        result, steps, hits = run(machine, services, symbols, args.max_steps, args.trace_symbol,
                                  args.trace_memory, args.watch_address, args.trace_limit, profile)
    finally:
        if profile:
            report = profile.report(args.profile_top)
            report['host_calls'] = dict(services.calls)
            report['display_refreshes'] = services.present_count
            args.profile.write_text(json.dumps(report, indent=2) + '\n')
        if args.framebuffer:
            args.framebuffer.write_bytes(services.framebuffer)
    print(json.dumps({'event': 'return', 'result': result, 'steps': steps,
                      'trace_hits': hits, 'calls': dict(services.calls),
                      'presents': services.present_count,
                      'memory_trace': dict(services.memory_trace.counts) if services.memory_trace else {},
                      'watch_hits': dict(services.memory_trace.watch_hits) if services.memory_trace else {}}),
          file=sys.stderr)
    return 0 if result == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
