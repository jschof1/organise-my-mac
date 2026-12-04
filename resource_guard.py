"""Opt-in macOS job gate and one-shot resource monitor (stdlib only).

Two tiers:
  heavy  builds, renders, large downloads. One at a time (exclusive lock).
  light  tests, type checks, small scripts. Up to LIGHT_SLOTS at once
         (4 on >=24 GiB Macs like the 32 GB MacBook Pro, 2 on 8 GB Macs
         like the Mac mini), alongside a heavy job.

`run` waits for capacity (default 5 minutes) instead of refusing at once, and
names the PID, elapsed time, and command holding any blocking lock.
CPU headroom is measured as idle CPU, not load average: macOS load counts
threads blocked on disk and network, so it reads 20 on a mostly idle Mac.
"""
import argparse
import fcntl
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import tempfile
import time

GIB = 1024 ** 3
DRIVE = Path('/Volumes/Jack Drive')
DRIVE_UUID = '77835823-7D54-386B-B6C2-2E65AB80C5B8'
DEFAULTS = {'CMAKE_BUILD_PARALLEL_LEVEL': '2', 'UV_THREADPOOL_SIZE': '2',
            'MAKEFLAGS': '-j2'}
TIERS = {
    # reserve_gib: home free space required; min_idle: idle CPU percent required;
    # load_factor: 5-minute load backstop as a multiple of logical CPUs (used
    # only when idle CPU cannot be measured, or as an extreme-overload guard).
    # Memory 'warning' is chronic on the 8 GB Mac mini (two Colima VMs), so
    # only 'critical' blocks; the old Mini guard had no memory check at all.
    'heavy': {'reserve_gib': 25, 'min_idle': 25, 'load_factor': 3.0,
              'memory_ok': ('normal', 'warning')},
    'light': {'reserve_gib': 10, 'min_idle': 10, 'load_factor': 5.0,
              'memory_ok': ('normal', 'warning')},
}


def detect_light_slots(total_ram_gib=None):
    """Scale light slots with physical RAM: 4 on >=24 GiB Macs, 2 otherwise."""
    override = os.environ.get('MAC_RESOURCE_GUARD_LIGHT_SLOTS')
    if override:
        try:
            return max(1, int(override))
        except ValueError:
            pass
    if total_ram_gib is None:
        try:
            out = subprocess.run(
                ['/usr/sbin/sysctl', '-n', 'hw.memsize'],
                capture_output=True, text=True, check=True, timeout=2).stdout.strip()
            total_ram_gib = int(out) / GIB
        except (OSError, ValueError, subprocess.SubprocessError):
            total_ram_gib = 8.0
    return 4 if total_ram_gib >= 24 else 2


LIGHT_SLOTS = detect_light_slots()
# Commands containing one of these argv tokens are checks, not builds: plain
# `run` treats them as light unless --heavy is given. Many existing agent
# scripts call `run --` for type checks and test suites.
LIGHT_TOKENS = {'test', 'tests', '--test', 'typecheck', 'type-check', 'lint',
                'check', 'tsc', 'jest', 'vitest', 'eslint', 'pytest', 'mocha'}


def looks_light(command):
    for arg in command:
        base = os.path.basename(arg)
        if base in LIGHT_TOKENS or base.split(':')[0] in ('test', 'lint', 'typecheck'):
            return True
    return False


RELIEF_MIN_FREE_GIB = 2
DEFAULT_WAIT_MINUTES = 5
POLL_SECONDS = 30
# Refusals keep the original contract (exit 1 and a stderr line starting
# 'Refused: '): agent retry wrappers such as gq and guard-retry.sh match it.
EXIT_BUSY = 1


def state_dir():
    return Path.home() / '.local/state/mac-resource-guard'


def try_lock(name):
    directory = state_dir()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle = (directory / name).open('a')
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return handle
    except BlockingIOError:
        handle.close()
        return None


def lock_held(name):
    handle = try_lock(name)
    if handle is None:
        return True
    handle.close()
    return False


def lock_holders(names):
    """Return [{lock, pid, elapsed, command}] for active holders of the named locks."""
    directory = state_dir()
    paths = [str(directory / name) for name in names if (directory / name).exists()]
    if not paths:
        return []
    try:
        lsof = subprocess.run(
            ['/usr/sbin/lsof', '-F', 'pn', *paths],
            capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return []
    if not lsof.stdout:
        return []
    by_lock = {}
    cur_pid = None
    for line in lsof.stdout.splitlines():
        if line.startswith('p'):
            try:
                cur_pid = int(line[1:])
            except ValueError:
                cur_pid = None
        elif line.startswith('n') and cur_pid is not None:
            lock_name = os.path.basename(line[1:])
            if lock_name in names:
                by_lock.setdefault(lock_name, set()).add(cur_pid)
    all_pids = sorted({pid for pids in by_lock.values() for pid in pids})
    if not all_pids:
        return []
    proc_info = {}
    try:
        ps = subprocess.run(
            ['/bin/ps', '-p', ','.join(str(p) for p in all_pids),
             '-o', 'pid=,etime=,args='],
            capture_output=True, text=True, timeout=3)
        for line in ps.stdout.splitlines():
            parts = line.strip().split(None, 2)
            if len(parts) == 3:
                try:
                    proc_info[int(parts[0])] = (parts[1], parts[2])
                except ValueError:
                    pass
    except (OSError, subprocess.SubprocessError):
        pass

    results = []
    for lock_name in names:
        pids = sorted(by_lock.get(lock_name, ()), reverse=True)
        if not pids:
            continue
        # Prefer the innermost guarded child command over the resource_guard.py wrapper PID.
        chosen = None
        for pid in pids:
            elapsed, cmd = proc_info.get(pid, ('?', '?'))
            if 'resource_guard.py' not in cmd:
                chosen = (pid, elapsed, cmd)
                break
        if chosen is None:
            pid = pids[0]
            elapsed, cmd = proc_info.get(pid, ('?', '?'))
            chosen = (pid, elapsed, cmd)
        pid, elapsed, cmd = chosen
        compact_cmd = re.sub(r'\s+', ' ', cmd).strip()
        parts = compact_cmd.split(' ', 1)
        if parts and len(parts[0]) > 25 and '/' in parts[0]:
            compact_cmd = os.path.basename(parts[0]) + (f' {parts[1]}' if len(parts) > 1 else '')
        if len(compact_cmd) > 110:
            compact_cmd = compact_cmd[:107] + '...'
        results.append({
            'lock': lock_name,
            'pid': pid,
            'elapsed': elapsed,
            'command': compact_cmd,
        })
    return results


def format_lock_holders(holders):
    return '; '.join(
        f"{h['lock']}: PID {h['pid']} ({h['elapsed']}) {h['command']}"
        for h in holders
    )


def free_gib(path):
    stat = os.statvfs(path)
    return stat.f_bavail * stat.f_frsize / GIB


def jack_drive():
    result = {'available': False, 'free_gib': None, 'error': None}
    try:
        if not os.path.ismount(DRIVE):
            raise ValueError('Jack Drive is not mounted')
        info = subprocess.run(['/usr/sbin/diskutil', 'info', '-plist', str(DRIVE)],
                              capture_output=True, check=True, timeout=3)
        volume = plistlib.loads(info.stdout)
        if (volume.get('VolumeUUID') != DRIVE_UUID or volume.get('Mounted') is False
                or volume.get('MountPoint') != str(DRIVE)):
            raise ValueError('Jack Drive mount identity does not match')
        result.update(available=True, free_gib=free_gib(DRIVE))
    except (OSError, ValueError, plistlib.InvalidFileException,
            subprocess.SubprocessError) as error:
        result['error'] = str(error)[:500]
    return result


def notification_state():
    try:
        with (state_dir() / 'status.json').open() as handle:
            saved = json.loads(handle.read(16385))
        value = saved.get('notification', {})
        attempt = value.get('last_attempt_at')
        return {'last_attempt_at': attempt if isinstance(attempt, (int, float)) else None,
                'error': str(value['error'])[:500] if value.get('error') else None}
    except (OSError, ValueError, AttributeError, TypeError):
        return {'last_attempt_at': None, 'error': None}


def memory_status():
    result = {'pressure': 'unknown', 'swap_used_gib': None, 'total_gib': None,
              'error': None}
    try:
        output = subprocess.run(
            ['/usr/sbin/sysctl', '-n', 'kern.memorystatus_vm_pressure_level',
             'vm.swapusage', 'hw.memsize'],
            capture_output=True, text=True, check=True, timeout=3).stdout.splitlines()
        result['pressure'] = {1: 'normal', 2: 'warning', 4: 'critical'}[int(output[0])]
        swap = re.search(r'used\s*=\s*([0-9.]+)M', output[1])
        if swap is None:
            raise ValueError('Unrecognised swap measurement')
        result['swap_used_gib'] = float(swap[1]) / 1024
        result['total_gib'] = int(output[2]) / GIB
    except (OSError, ValueError, IndexError, KeyError, subprocess.SubprocessError) as error:
        result.update(pressure='unknown', error=str(error)[:500])
    return result


def cpu_idle_percent():
    # Two samples one second apart; the first top sample is since boot.
    output = subprocess.run(['/usr/bin/top', '-l', '2', '-s', '1', '-n', '0'],
                            capture_output=True, text=True, check=True, timeout=10).stdout
    samples = re.findall(r'CPU usage:.*?([0-9.]+)% idle', output)
    if not samples:
        raise ValueError('No CPU idle measurement returned')
    return float(samples[-1])


def diagnose():
    current = status()
    current['diagnostics'] = {'top_cpu': [], 'top_memory': [], 'errors': [],
                              'cpu_note': 'ps recent CPU estimate; 100% is one core',
                              'memory_note': 'top footprint includes compressed memory'}
    details = current['diagnostics']
    try:
        output = subprocess.run(['/bin/ps', '-axo', 'pid=,ppid=,pcpu=,comm='],
                                capture_output=True, text=True, check=True, timeout=5)
        processes = []
        for line in output.stdout.splitlines():
            pid, parent, cpu, executable = line.split(None, 3)
            processes.append({'pid': int(pid), 'parent_pid': int(parent),
                              'cpu_percent': float(cpu), 'executable': executable})
        details['top_cpu'] = sorted(processes, key=lambda p: p['cpu_percent'], reverse=True)[:10]
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        details['errors'].append('CPU process measurement failed: ' + str(error)[:500])
    try:
        output = subprocess.run(
            ['/usr/bin/top', '-l', '1', '-n', '10', '-o', 'mem',
             '-stats', 'pid,command,mem,cmprs'],
            capture_output=True, text=True, check=True, timeout=15)
        for line in output.stdout.splitlines():
            match = re.fullmatch(r'\s*(\d+)\s+(.+?)\s+(\S+)\s+(\S+)\s*', line)
            if match:
                details['top_memory'].append({'pid': int(match[1]), 'name': match[2],
                                              'footprint': match[3], 'compressed': match[4]})
        if not details['top_memory']:
            raise ValueError('No process memory measurements returned')
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        details['errors'].append('Memory process measurement failed: ' + str(error)[:500])
    return current


def measure():
    result = {'checked_at': time.time(), 'home': str(Path.home()),
              'home_free_gib': None, 'load_1m': None, 'load_5m': None,
              'cpu_idle_percent': None, 'logical_cpus': os.cpu_count(),
              'disk_status': 'unknown', 'errors': []}
    try:
        free = result['home_free_gib'] = free_gib(Path.home())
        result['disk_status'] = ('critical' if free < TIERS['light']['reserve_gib'] else
                                 'low' if free < TIERS['heavy']['reserve_gib'] else 'healthy')
    except OSError as error:
        result['errors'].append('Home volume measurement failed: ' + str(error))
    try:
        result['load_1m'], result['load_5m'], _ = os.getloadavg()
    except OSError as error:
        result['errors'].append('Load measurement failed: ' + str(error))
    try:
        result['cpu_idle_percent'] = cpu_idle_percent()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        result['errors'].append('CPU idle measurement failed: ' + str(error)[:300])
    result['memory'] = memory_status()
    return result


def tier_reasons(m, tier, relief=False):
    limits = TIERS[tier]
    reasons = []
    free = m['home_free_gib']
    if free is None:
        reasons.append('Home volume free space unknown')
    elif relief:
        if free < RELIEF_MIN_FREE_GIB:
            reasons.append(f'Relief jobs need at least {RELIEF_MIN_FREE_GIB} GiB free for scratch writes')
    elif free < limits['reserve_gib']:
        reasons.append(f"Home volume has {free:.1f} GiB free, below the "
                       f"{limits['reserve_gib']} GiB {tier} reserve")
    cpus = m['logical_cpus']
    idle = m['cpu_idle_percent']
    if relief:
        # Relief is low-priority disk/network work and the only way to restore
        # space, so CPU contention never blocks it; critical memory still does.
        cpus = idle = None
    load = m['load_5m']
    if idle is not None:
        if idle < limits['min_idle']:
            reasons.append(f"CPU {idle:.0f}% idle, {tier} jobs need {limits['min_idle']}%")
    # Load is only a fallback: with idle CPU measured, high load is disk/network
    # waits (it read 82 on a 38%-idle MacBook during a file scan).
    if idle is None and cpus and load is not None and load > cpus * limits['load_factor']:
        reasons.append(f"5-minute load {load:.1f} exceeds {limits['load_factor']:g}x {cpus} CPUs")
    if idle is None and (not cpus or load is None) and not relief:
        reasons.append('CPU headroom could not be measured')
    pressure = m['memory']['pressure']
    if pressure not in limits['memory_ok']:
        reasons.append('Memory pressure is ' + pressure)
    return reasons


def status():
    result = measure()
    result['notification'] = notification_state()
    result['light_slots'] = LIGHT_SLOTS
    result['heavy_job_running'] = lock_held('heavy.lock')
    light_names = [f'light-{i}.lock' for i in range(LIGHT_SLOTS)]
    held_light = [name for name in light_names if lock_held(name)]
    result['light_jobs_running'] = len(held_light)
    held_names = (['heavy.lock'] if result['heavy_job_running'] else []) + held_light
    holders = lock_holders(held_names) if held_names else []
    result['lock_holders'] = holders
    heavy_holders = [h for h in holders if h['lock'] == 'heavy.lock']
    light_holders = [h for h in holders if h['lock'].startswith('light-')]

    heavy = tier_reasons(result, 'heavy')
    if result['heavy_job_running']:
        detail = format_lock_holders(heavy_holders)
        msg = 'Another guarded heavy job holds the lock'
        heavy.append(f'{msg} ({detail})' if detail else msg)
    light = tier_reasons(result, 'light')
    if result['light_jobs_running'] >= LIGHT_SLOTS:
        detail = format_lock_holders(light_holders)
        msg = f'All {LIGHT_SLOTS} light job slots are in use'
        light.append(f'{msg} ({detail})' if detail else msg)
    result['reasons'] = heavy  # kept for older callers
    result['heavy_allowed'] = not heavy
    result['light_reasons'] = light
    result['light_allowed'] = not light
    result['jack_drive'] = jack_drive()
    return result


def acquire(tier):
    if tier == 'heavy':
        handle = try_lock('heavy.lock')
        if handle is not None:
            return handle, None
        detail = format_lock_holders(lock_holders(['heavy.lock']))
        msg = 'Another guarded heavy job holds the lock'
        return None, (f'{msg} ({detail})' if detail else msg)
    light_names = [f'light-{i}.lock' for i in range(LIGHT_SLOTS)]
    for name in light_names:
        handle = try_lock(name)
        if handle is not None:
            return handle, None
    detail = format_lock_holders(lock_holders(light_names))
    msg = f'All {LIGHT_SLOTS} light job slots are in use'
    return None, (f'{msg} ({detail})' if detail else msg)


def stamp():
    return time.strftime('%H:%M:%S')


def _dedupe_key(message):
    # Ignore ticking elapsed durations like "(01:23)" when deciding whether to reprint.
    return re.sub(r'\([0-9:-]+\)', '()', message)


def run_command(command, tier='heavy', relief=False, wait_minutes=DEFAULT_WAIT_MINUTES):
    # relief: a job that frees local space (verified offload to an external drive).
    # It keeps the heavy lock and the CPU and memory checks, but skips the disk
    # reserve, which would otherwise block the only work that restores it.
    deadline = time.monotonic() + max(0, wait_minutes) * 60
    last_key = None
    while True:
        # Measure before locking: measuring takes ~1 s (top), and holding the
        # lock meanwhile makes other waiters see a phantom running job.
        handle = None
        reasons = tier_reasons(measure(), tier, relief)
        if not reasons:
            handle, busy = acquire(tier)
            if handle is not None:
                break
            reasons = [busy]
        message = '; '.join(reasons)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            print(f'Refused: {message} [{tier} tier]', file=sys.stderr)
            return EXIT_BUSY
        key = _dedupe_key(message)
        if key != last_key:
            print(f'[{stamp()}] Waiting ({tier}, up to {remaining / 60:.1f} min more): {message}',
                  file=sys.stderr, flush=True)
            last_key = key
        time.sleep(min(POLL_SECONDS, remaining))
    if last_key:
        print(f'[{stamp()}] Capacity available; starting', file=sys.stderr, flush=True)
    env = os.environ.copy()
    for key, value in DEFAULTS.items():
        env.setdefault(key, value)
    child = subprocess.Popen(['/usr/bin/nice', '-n', '10', *command],
                             env=env, pass_fds=(handle.fileno(),))
    try:
        while True:
            try:
                return child.wait()
            except KeyboardInterrupt:
                # Terminal SIGINT reaches the child too; retain the lock until exit.
                continue
    finally:
        handle.close()


def notify(message):
    script = ('on run argv\n'
              'display notification (item 1 of argv) with title "Mac Resource Guard"\n'
              'end run')
    try:
        subprocess.run(['/usr/bin/osascript', '-e', script, message],
                       capture_output=True, check=True, timeout=5)
        return None
    except (OSError, subprocess.SubprocessError) as error:
        detail = getattr(error, 'stderr', b'') or b''
        if isinstance(detail, bytes):
            detail = detail.decode(errors='replace')
        return (str(error) + ': ' + detail)[:500]


def write_status(current):
    destination = state_dir() / 'status.json'
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', dir=state_dir(), delete=False) as handle:
            temporary = handle.name
            json.dump(current, handle, indent=2, allow_nan=False)
            handle.write('\n')
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


def monitor():
    handle = try_lock('monitor.lock')
    if handle is None:
        raise OSError('Another monitor pass is running')
    try:
        current = status()
        alerts = []
        if current['memory']['pressure'] not in ('normal', 'unknown'):
            alerts.append('Memory pressure: ' + current['memory']['pressure'])
        if current['disk_status'] in ('low', 'critical'):
            alerts.append(f"Home disk {current['disk_status']}: {current['home_free_gib']:.1f} GiB free")
        idle = current['cpu_idle_percent']
        if idle is not None and idle < TIERS['light']['min_idle']:
            alerts.append(f'CPU saturated: {idle:.0f}% idle')
        last = current['notification']['last_attempt_at']
        if alerts and (last is None or current['checked_at'] - last >= 3600):
            current['notification'] = {'last_attempt_at': current['checked_at'],
                                       'error': notify('; '.join(alerts))}
        write_status(current)
        return current
    finally:
        handle.close()


def display(current, as_json):
    if as_json:
        print(json.dumps(current, indent=2, allow_nan=False))
        return
    free = current['home_free_gib']
    print(f"Home free GiB: {free:.1f} ({current['disk_status']})" if free is not None
          else 'Home free GiB: unknown')
    idle = current['cpu_idle_percent']
    print(f"CPU idle: {f'{idle:.0f}%' if idle is not None else 'unknown'}; "
          f"load 1m/5m: {current['load_1m']:.1f}/{current['load_5m']:.1f}; "
          f"logical CPUs: {current['logical_cpus']}")
    print(f"Memory pressure: {current['memory']['pressure']}; "
          f"swap used GiB: {current['memory']['swap_used_gib']}")
    for tier in ('heavy', 'light'):
        allowed = current[tier + '_allowed']
        reasons = current['reasons'] if tier == 'heavy' else current['light_reasons']
        print(f"{tier.capitalize()} jobs: " + ('allowed' if allowed else 'waiting'))
        for reason in reasons:
            print('  ' + reason)
    slots = current.get('light_slots', LIGHT_SLOTS)
    print(f"Running: heavy {'yes' if current['heavy_job_running'] else 'no'}, "
          f"light {current['light_jobs_running']}/{slots}")
    for holder in current.get('lock_holders', []):
        print(f"  {holder['lock']}: PID {holder['pid']} ({holder['elapsed']}) {holder['command']}")
    drive = current['jack_drive']
    print('Jack Drive: ' + (f"available, {drive['free_gib']:.1f} GiB free"
                            if drive['available'] else 'unavailable: ' + drive['error']))
    for error in current['errors']:
        print('Measurement error: ' + error)
    if current['notification']['error']:
        print('Notification failure: ' + current['notification']['error'])
    if 'diagnostics' in current:
        details = current['diagnostics']
        print('Top CPU (' + details['cpu_note'] + '):')
        for process in details['top_cpu']:
            print(f"  {process['pid']:6} {process['cpu_percent']:6.1f}% {process['executable']}")
        print('Top memory (' + details['memory_note'] + '):')
        for process in details['top_memory']:
            print(f"  {process['pid']:6} {process['footprint']:>8} {process['name']}")
        for error in details['errors']:
            print('  ' + error)
    else:
        print('Process breakdown: mac-resource-guard diagnose')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='action', required=True)
    for action in ('status', 'check', 'monitor', 'diagnose'):
        sub = commands.add_parser(action)
        sub.add_argument('--json', action='store_true')
        if action == 'check':
            sub.add_argument('--light', action='store_true',
                             help='exit 0 when a light job could start')
    for action, help_text in (('run', 'run a guarded job, waiting for capacity'),
                              ('relief', 'run a space-freeing job (offload) below the disk reserve')):
        sub = commands.add_parser(action, help=help_text)
        if action == 'run':
            sub.add_argument('--light', action='store_true',
                             help=f'tests, checks, small scripts: lower thresholds, {LIGHT_SLOTS} slots')
            sub.add_argument('--heavy', action='store_true',
                             help='force the heavy tier even for check-like commands')
        sub.add_argument('--wait', type=float, default=DEFAULT_WAIT_MINUTES, metavar='MINUTES',
                         help=f'how long to wait for capacity (default {DEFAULT_WAIT_MINUTES})')
        sub.add_argument('--no-wait', dest='wait', action='store_const', const=0,
                         help='refuse immediately when capacity is unavailable')
        sub.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if args.action in ('run', 'relief') and (len(args.command) < 2 or args.command[0] != '--'):
        parser.error(args.action + ' requires -- command args...')
    try:
        if args.action in ('run', 'relief'):
            command = args.command[1:]
            light = getattr(args, 'light', False) or (
                args.action == 'run' and not args.heavy and looks_light(command))
            tier = 'light' if light or args.action == 'relief' else 'heavy'
            return run_command(command, tier=tier,
                               relief=args.action == 'relief', wait_minutes=args.wait)
        current = (monitor() if args.action == 'monitor' else
                   diagnose() if args.action == 'diagnose' else status())
        display(current, args.json)
        if args.action == 'check':
            return int(not current['light_allowed' if args.light else 'heavy_allowed'])
        return 0
    except (OSError, subprocess.SubprocessError) as error:
        print('Resource guard error: ' + str(error), file=sys.stderr)
        return 1


if __name__ == '__main__':
    code = main()
    sys.exit(128 - code if code < 0 else code)
