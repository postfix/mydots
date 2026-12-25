#!/usr/bin/python3 -I
"""Runtime power profiles for warhammer: Ryzen 7950X3D + two RTX 3090s."""
import argparse
import csv
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time

SYS = Path('/sys')
PROC = Path('/proc')
DEV = Path('/dev')
STATE = Path('/run/pc-power-saving/state.json')
LOGS = Path('/run')
CPU = SYS / 'devices/system/cpu'
GPU = '0000:03:00.0'
PRIMARY = '0000:01:00.0'
FUNCTIONS = {GPU: '0x2204', '0000:03:00.1': '0x1aef'}
CAP_KHZ = 2_000_000


class Unsafe(RuntimeError):
    pass


def run(*args):
    try:
        return subprocess.run(args, check=True, capture_output=True, text=True, timeout=30).stdout.strip()
    except subprocess.CalledProcessError as exc:
        raise Unsafe(f'{args[0]} failed: {exc.stderr.strip() or exc}') from exc


def read(path):
    return path.read_text().strip()


def write(path, value):
    path.write_text(str(value) + '\n')


def save(state):
    temporary = STATE.with_suffix('.tmp')
    temporary.write_text(json.dumps(state, indent=2) + '\n')
    temporary.replace(STATE)


def check_state_path(path, *, directory=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        if directory:
            raise
        return
    correct_type = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if (not correct_type or info.st_uid != 0 or info.st_mode & 0o077
            or (not directory and info.st_nlink != 1)):
        raise Unsafe(f'Unsafe recovery path: {path}')


def valid_driver(value):
    return isinstance(value, str) and re.fullmatch(r'[a-zA-Z0-9_][a-zA-Z0-9_-]*', value)


def load_state():
    if not STATE.exists():
        return {}
    state = json.loads(STATE.read_text())
    if not isinstance(state, dict) or state.keys() - {'gpu_limit', 'detached_gpu'}:
        raise Unsafe('Invalid recovery state.')
    if 'gpu_limit' in state:
        limit = state['gpu_limit']
        if (not isinstance(limit, dict) or limit.keys() != {'uuid', 'watts'}
                or not isinstance(limit['uuid'], str)
                or not re.fullmatch(r'GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', limit['uuid'])
                or type(limit['watts']) not in (int, float)
                or not 0 < limit['watts'] < float('inf')):
            raise Unsafe('Invalid primary GPU recovery state.')
    if 'detached_gpu' in state:
        devices = state['detached_gpu']
        if not isinstance(devices, dict) or devices.keys() != FUNCTIONS.keys():
            raise Unsafe('Invalid PCI recovery targets.')
        for values in devices.values():
            if (not isinstance(values, dict) or values.keys() != {'driver', 'override', 'control'}
                    or (values['driver'] is not None and not valid_driver(values['driver']))
                    or (values['override'] != '' and not valid_driver(values['override']))
                    or values['control'] not in ('on', 'auto')):
                raise Unsafe('Invalid PCI recovery settings.')
    return state


def policies():
    return sorted((CPU / 'cpufreq').glob('policy[0-9]*'))


def driver(device):
    link = device / 'driver'
    return link.resolve().name if link.is_symlink() else None


def apply_cpu_profile(command):
    mode = CPU / 'amd_pstate/status'
    boost = CPU / 'cpufreq/boost'
    if not policies() or not mode.exists():
        raise Unsafe('Expected AMD P-State CPU controls are unavailable.')

    profile, governor, preference, boost_value = {
        'perf': ('performance', 'performance', 'performance', '1'),
        'balanced': ('balanced', 'powersave', 'balance_performance', '1'),
        'save': ('power-saver', 'powersave', 'power', '0'),
    }[command]
    if read(mode) != 'active':
        write(mode, 'active')
        run('systemctl', 'restart', 'power-profiles-daemon')
    active_policies = policies()
    if not active_policies:
        raise Unsafe('No CPU policies available in active AMD P-State mode.')
    # While the global switch is off, the kernel rejects every per-policy boost write with EINVAL, and
    # power-profiles-daemon makes one on each profile change. Keep it on and control boost per policy.
    write(boost, '1')
    run('powerprofilesctl', 'set', profile)

    expected = {mode: 'active', boost: '1'}
    for policy in active_policies:
        # Boost comes first because it changes cpuinfo_max_freq.
        write(policy / 'boost', boost_value)
        expected[policy / 'boost'] = boost_value
        minimum = read(policy / 'cpuinfo_min_freq')
        maximum = int(read(policy / 'cpuinfo_max_freq'))
        if command == 'save':
            maximum = min(CAP_KHZ, maximum)
        # Reset the floor to the hardware minimum first: the kernel rejects a minimum above the current maximum.
        write(policy / 'scaling_min_freq', minimum)
        # Performance pins the floor to the maximum so cores never idle-clock down and ramp up late on a burst.
        floor = str(maximum) if command == 'perf' else minimum
        settings = {
            policy / 'scaling_max_freq': str(maximum),
            policy / 'scaling_governor': governor,
            policy / 'energy_performance_preference': preference,
            policy / 'scaling_min_freq': floor,
        }
        for path, value in settings.items():
            write(path, value)
        expected.update(settings)

    if run('powerprofilesctl', 'get') != profile:
        raise Unsafe(f'Power profile did not stick: expected {profile}.')
    for path, value in expected.items():
        if read(path) != value:
            raise Unsafe(f'{path} did not stick: expected {value}.')
    print(f'CPU profile: {profile}, boost {"on" if boost_value == "1" else "off"}.')


def gpu_limit_on(state):
    row = next(csv.reader([run('nvidia-smi', '-i', PRIMARY,
        '--query-gpu=uuid,power.limit,power.min_limit', '--format=csv,noheader,nounits')]))
    uuid, current, minimum = (part.strip() for part in row)
    if 'gpu_limit' not in state:
        state['gpu_limit'] = {'uuid': uuid, 'watts': float(current)}
        save(state)
    watts = float(minimum)
    run('nvidia-smi', '-i', uuid, '-pl', str(watts))
    actual = float(run('nvidia-smi', '-i', uuid, '--query-gpu=power.limit',
                       '--format=csv,noheader,nounits'))
    if abs(actual - watts) > 0.1:
        raise Unsafe('Primary GPU power limit did not stick.')
    print(f'Primary GPU: minimum supported power limit ({watts:g} W).')


def gpu_limit_off(state):
    old = state.get('gpu_limit')
    if old:
        uuid = run('nvidia-smi', '-i', PRIMARY, '--query-gpu=uuid', '--format=csv,noheader')
        if uuid != old['uuid']:
            raise Unsafe('Saved power limit does not belong to the primary GPU.')
        run('nvidia-smi', '-i', old['uuid'], '-pl', str(old['watts']))
        actual = float(run('nvidia-smi', '-i', old['uuid'], '--query-gpu=power.limit',
                           '--format=csv,noheader,nounits'))
        if abs(actual - old['watts']) > 0.1:
            raise Unsafe('Original primary GPU power limit did not stick.')
        del state['gpu_limit']
        save(state)
        print('Primary GPU: restored original power limit.')


def detach_preflight():
    devices = [SYS / 'bus/pci/devices' / bdf for bdf in FUNCTIONS]
    for device in devices:
        if read(device / 'vendor') != '0x10de' or read(device / 'device') != FUNCTIONS[device.name]:
            raise Unsafe(f'Unexpected PCI hardware at {device.name}; refusing to detach.')
    if read(devices[0] / 'boot_vga') == '1':
        raise Unsafe('Second GPU is the boot display; refusing to detach.')
    nodes = []
    for card in (SYS / 'class/drm').glob('card[0-9]*'):
        if '-' in card.name or (card / 'device').resolve() != devices[0].resolve():
            continue
        for connector in (SYS / 'class/drm').glob(card.name + '-*/status'):
            if read(connector) == 'connected':
                raise Unsafe('A monitor is connected to the second GPU; refusing to detach.')
    for link in (DEV / 'dri/by-path').glob(f'pci-{GPU}-*'):
        nodes.append(str(link.resolve()))
    info = PROC / 'driver/nvidia/gpus' / GPU / 'information'
    if driver(devices[0]) == 'nvidia':
        minor = next((line.split(':', 1)[1].strip() for line in read(info).splitlines()
                      if line.startswith('Device Minor:')), None)
        if minor is None or not minor.isdecimal():
            raise Unsafe('Cannot identify the second NVIDIA device node.')
        nodes.append(str(DEV / ('nvidia' + minor)))
    for card in (SYS / 'class/sound').glob('card[0-9]*'):
        if (card / 'device').resolve() == devices[1].resolve():
            card_number = card.name.removeprefix('card')
            node = re.compile(rf'[a-z]+C{re.escape(card_number)}(?:D[0-9]+[cp]?)?')
            nodes.extend(str(p) for p in (DEV / 'snd').glob('*') if node.fullmatch(p.name))
    for device in devices:
        nodes.extend(str(DEV / 'vfio/devices' / p.name) for p in (device / 'vfio-dev').glob('vfio*'))
    group = devices[0] / 'iommu_group'
    if not group.exists():
        raise Unsafe('No IOMMU group is available for safe VFIO binding.')
    if {p.name for p in (group / 'devices').iterdir()} != set(FUNCTIONS):
        raise Unsafe('Second GPU shares its IOMMU group with other devices.')
    nodes.append(str(DEV / 'vfio' / group.resolve().name))
    nodes = [n for n in nodes if Path(n).exists()]
    if nodes:
        result = subprocess.run(['fuser', '-v', *nodes], capture_output=True, text=True, timeout=30)
        if result.returncode != 1 or result.stderr.strip():
            raise Unsafe('Second GPU has clients or its use could not be checked. Log out of GNOME, '
                         'stop GPU jobs, and retry from a text console.\n' + result.stdout + result.stderr)
    return devices


def restore_devices(old):
    # Restore audio before the GPU so both functions are awake before NVIDIA probes.
    for bdf in reversed(FUNCTIONS):
        values = old[bdf]
        device = SYS / 'bus/pci/devices' / bdf
        write(device / 'power/control', 'on')
        if driver(device) != values['driver']:
            if driver(device):
                write(device / 'driver/unbind', bdf)
            write(device / 'driver_override', values['driver'] or '')
            if values['driver']:
                run('modprobe', values['driver'])
                write(SYS / 'bus/pci/drivers_probe', bdf)
                if driver(device) != values['driver']:
                    raise Unsafe(f'Could not reattach {bdf}; reboot to recover.')
        write(device / 'driver_override', values['override'])
        write(device / 'power/control', values['control'])


def detach_gpu(state):
    if 'detached_gpu' in state:
        if all(driver(SYS / 'bus/pci/devices' / b) == 'vfio-pci' for b in FUNCTIONS):
            print('Second GPU: already detached. See status for its actual power state.')
            return
        raise Unsafe('A previous detach was incomplete. Run attach before retrying.')
    devices = detach_preflight()
    run('modprobe', 'vfio-pci')
    if read(SYS / 'module/vfio_pci/parameters/disable_idle_d3').lower() not in ('n', '0'):
        raise Unsafe('VFIO idle power saving is disabled; refusing to change global VFIO settings.')
    old = {d.name: {'driver': driver(d), 'control': read(d / 'power/control'),
                   'override': read(d / 'driver_override').replace('(null)', '')} for d in devices}
    state['detached_gpu'] = old
    save(state)
    try:
        for device in devices:
            write(device / 'driver_override', 'vfio-pci')
            if driver(device):
                write(device / 'driver/unbind', device.name)
            write(SYS / 'bus/pci/drivers_probe', device.name)
            if driver(device) != 'vfio-pci':
                raise Unsafe(f'VFIO binding failed for {device.name}.')
            write(device / 'power/control', 'auto')
    except Exception:
        restore_devices(old)
        del state['detached_gpu']
        save(state)
        raise
    for _ in range(20):
        if all(read(d / 'power/runtime_status') == 'suspended' for d in devices):
            break
        time.sleep(0.1)
    print('Second GPU: detached from NVIDIA, bound to VFIO with runtime power saving.')
    for d in devices:
        print(f"  {d.name}: {read(d / 'power_state')}, {read(d / 'power/runtime_status')}")
    print('D3hot reduces power; D3cold requires motherboard support. Neither is a wattage measurement.')


def attach_gpu(state):
    if 'detached_gpu' in state:
        detach_preflight()
        restore_devices(state['detached_gpu'])
        del state['detached_gpu']
        save(state)
        print('Second GPU: original drivers and runtime power policy restored.')


def status():
    print('CPU driver mode:', read(CPU / 'amd_pstate/status'))
    boosts = {read(p / 'boost') for p in policies()}
    print('CPU boost:', {'0': 'off', '1': 'on'}.get(boosts.pop(), 'unknown') if len(boosts) == 1 else 'mixed')
    if read(CPU / 'cpufreq/boost') == '0':
        print('Global boost switch is off: power profile changes fail until a profile is applied with this script.')
    settings = {(read(p / 'scaling_governor'), read(p / 'scaling_min_freq'),
                 read(p / 'scaling_max_freq'), read(p / 'energy_performance_preference')
                 if (p / 'energy_performance_preference').exists() else 'unavailable') for p in policies()}
    for governor, low, high, epp in sorted(settings):
        print(f'CPU policy: {governor}, {int(low)/1000:g}–{int(high)/1000:g} MHz, EPP {epp}')
    print('Power profile:', run('powerprofilesctl', 'get'))
    for bdf in FUNCTIONS:
        d = SYS / 'bus/pci/devices' / bdf
        print(f'{bdf}: driver={driver(d)}, power={read(d / "power_state")}, '
              f'runtime={read(d / "power/runtime_status")}')
    print('Automatic suspend is not changed. Settings reset on reboot.')


def request(actions):
    """Ask systemd to run the actions as root, and show what they printed."""
    failed = False
    for action in actions:
        log = LOGS / f'power-save-{action}.log'
        before = log.stat().st_mtime_ns if log.exists() else None
        result = subprocess.run(['systemctl', 'start', f'power-save@{action}.service'],
                                capture_output=True, text=True)
        failed = failed or result.returncode != 0
        stream = sys.stderr if result.returncode else sys.stdout
        if log.exists() and log.stat().st_mtime_ns != before:
            print(log.read_text(), end='', file=stream)
        elif result.returncode:
            print(f'{result.stderr}ERROR: {action} did not run. Check that you are in the power group '
                  'and that it is installed (sudo ./install-power-save.sh).',
                  file=stream)
    return int(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    profiles = ('perf', 'balanced', 'save')
    parser.add_argument('command', choices=(*profiles, 'status', 'detach', 'attach'))
    gpu = parser.add_mutually_exclusive_group()
    gpu.add_argument('-a', action='store_const', const='attach', dest='gpu',
                     help='attach the second GPU when applying a profile')
    gpu.add_argument('-d', action='store_const', const='detach', dest='gpu',
                     help='detach the second GPU when applying a profile')
    args = parser.parse_args()
    if args.gpu and args.command not in profiles:
        parser.error('-a and -d require a power profile.')
    os.environ['PATH'] = '/usr/sbin:/usr/bin:/sbin:/bin'
    if args.command == 'status':
        status()
        return 0
    if os.geteuid() != 0:
        return request([args.command, *([args.gpu] if args.gpu else [])])
    os.umask(0o077)
    STATE.parent.mkdir(mode=0o700, exist_ok=True)
    check_state_path(STATE.parent, directory=True)
    lock_path = STATE.parent / 'lock'
    check_state_path(lock_path)
    with lock_path.open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        check_state_path(STATE)
        check_state_path(STATE.with_suffix('.tmp'))
        state = load_state()
        actions = {'detach': detach_gpu, 'attach': attach_gpu}
        if args.command in actions:
            actions[args.command](state)
        else:
            apply_cpu_profile(args.command)
            limit = gpu_limit_on if args.command == 'save' else gpu_limit_off
            errors = []
            # Profiles leave the second GPU alone unless -a or -d asks otherwise.
            for action in (limit, *([actions[args.gpu]] if args.gpu else [])):
                try:
                    action(state)
                except (Unsafe, OSError, ValueError, subprocess.SubprocessError) as exc:
                    errors.append(str(exc))
            if errors:
                raise Unsafe('\n'.join(errors))
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (Unsafe, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f'ERROR: {exc}\nRetry the profile or use attach to recover the second GPU. Reboot also resets changes.', file=sys.stderr)
        sys.exit(1)
