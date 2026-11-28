import argparse
from collections import deque
import json
from pathlib import Path
import sys

from ruk.exword import EXWord
from ruk.jcore.edl import run_edl
from ruk.jcore.edl_hle import EDLServices


def run(machine, services, symbols, max_steps, trace_symbol=None):
    cpu = machine.cpu
    recent = deque(maxlen=32)
    target = symbols.get(trace_symbol) if trace_symbol else None
    if trace_symbol and target is None:
        raise ValueError(f'Unknown trace symbol: {trace_symbol}')
    hits = 0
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
                if hits <= 128:
                    print(json.dumps({'event': 'trace', 'step': step, 'pc': hex(pc),
                                      'regs': [hex(cpu.regs[i]) for i in range(16)]}),
                          file=sys.stderr)
            if not services.dispatch():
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
    parser.add_argument('--framebuffer', type=Path)
    args = parser.parse_args()
    if args.max_steps <= 0:
        parser.error('--max-steps must be positive')
    machine = EXWord(**{k: getattr(args, k).read_bytes() if getattr(args, k) else None
                        for k in ('rom', 'ram', 'rs', 'il')})
    services = EDLServices(machine, args.root or args.edl.parent, args.edl, args.script, args.arg)
    symbols = run_edl(machine, args.edl, services)
    try:
        result, steps, hits = run(machine, services, symbols, args.max_steps, args.trace_symbol)
    finally:
        if args.framebuffer:
            args.framebuffer.write_bytes(services.framebuffer)
    print(json.dumps({'event': 'return', 'result': result, 'steps': steps,
                      'trace_hits': hits, 'calls': dict(services.calls),
                      'presents': services.present_count}), file=sys.stderr)
    return 0 if result == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
