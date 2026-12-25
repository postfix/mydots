from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import stat
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).with_name('power-save.py')


class PowerSaveTest(unittest.TestCase):
    def setUp(self):
        self.script = runpy.run_path(str(SCRIPT))
        self.scope = self.script['load_state'].__globals__
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.scope.update(STATE=self.root / 'state.json', SYS=self.root / 'sys',
                          DEV=self.root / 'dev', PROC=self.root / 'proc')

    def test_sound_clients_match_the_full_card_number(self):
        sys = self.scope['SYS']
        devices = sys / 'bus/pci/devices'
        group = sys / 'group'
        (group / 'devices').mkdir(parents=True)
        for bdf, device_id in self.scope['FUNCTIONS'].items():
            device = devices / bdf
            device.mkdir(parents=True)
            (device / 'vendor').write_text('0x10de')
            (device / 'device').write_text(device_id)
            (group / 'devices' / bdf).symlink_to(device)
        gpu = devices / self.scope['GPU']
        (gpu / 'boot_vga').write_text('0')
        (gpu / 'iommu_group').symlink_to(group)
        card = sys / 'class/sound/card1'
        card.mkdir(parents=True)
        (card / 'device').symlink_to(devices / '0000:03:00.1')

        snd = self.scope['DEV'] / 'snd'
        snd.mkdir(parents=True)
        (snd / 'controlC10').touch()
        (snd / 'pcmC10D0p').touch()
        with patch('subprocess.run') as fuser:
            self.scope['detach_preflight']()
            fuser.assert_not_called()
            target = snd / 'pcmC1D0p'
            target.touch()
            fuser.return_value = SimpleNamespace(returncode=1, stdout='', stderr='')
            self.scope['detach_preflight']()
            fuser.return_value = SimpleNamespace(returncode=1, stdout='', stderr='Could not inspect device')
            with self.assertRaisesRegex(self.scope['Unsafe'], 'Could not inspect device'):
                self.scope['detach_preflight']()
            fuser.return_value = SimpleNamespace(returncode=0, stdout='', stderr='')
            with self.assertRaisesRegex(self.scope['Unsafe'], 'has clients'):
                self.scope['detach_preflight']()
            self.assertEqual(fuser.call_args.args[0], ['fuser', '-v', str(target)])

    def test_recovery_paths_reject_links_and_shared_permissions(self):
        state = self.scope['STATE']
        state.symlink_to(self.root / 'missing')
        with self.assertRaises(self.scope['Unsafe']):
            self.scope['check_state_path'](state)
        with patch.object(Path, 'lstat', return_value=SimpleNamespace(
                st_mode=stat.S_IFDIR | 0o755, st_uid=0, st_nlink=1)):
            with self.assertRaises(self.scope['Unsafe']):
                self.scope['check_state_path'](self.root, directory=True)

    def test_recovery_state_rejects_unknown_pci_targets(self):
        self.scope['STATE'].write_text(json.dumps({'detached_gpu': {'0000:01:00.0': {}}}))
        with self.assertRaisesRegex(self.scope['Unsafe'], 'Invalid PCI recovery targets'):
            self.scope['load_state']()

    def test_recovery_state_rejects_invalid_runtime_policy(self):
        devices = {bdf: {'driver': None, 'override': '', 'control': 'invalid'}
                   for bdf in self.scope['FUNCTIONS']}
        self.scope['STATE'].write_text(json.dumps({'detached_gpu': devices}))
        with self.assertRaisesRegex(self.scope['Unsafe'], 'Invalid PCI recovery settings'):
            self.scope['load_state']()

    def test_power_limit_restore_refuses_a_different_primary_gpu(self):
        state = {'gpu_limit': {'uuid': 'GPU-12345678-1234-1234-1234-123456789abc', 'watts': 350.0}}
        with patch('subprocess.run', return_value=SimpleNamespace(stdout='GPU-other')) as command:
            with self.assertRaisesRegex(self.scope['Unsafe'], 'does not belong to the primary GPU'):
                self.scope['gpu_limit_off'](state)
        self.assertEqual(command.call_count, 1)
        self.assertIn('--query-gpu=uuid', command.call_args.args[0])
        self.assertIn('gpu_limit', state)

    def test_cli_rejects_unsafe_state_before_applying_profile(self):
        state_dir = self.root / 'recovery'
        state_dir.mkdir(mode=0o700)
        state = state_dir / 'state.json'
        state.symlink_to(self.root / 'missing')
        self.scope['STATE'] = state
        root_directory = SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_uid=0, st_nlink=1)
        real_lstat = Path.lstat
        with (patch('sys.argv', [str(SCRIPT), 'save']),
              patch('os.geteuid', return_value=0),
              patch('os.umask'),
              patch.dict('os.environ'),
              patch.object(Path, 'lstat', lambda path: root_directory if path == state_dir else real_lstat(path)),
              patch.dict(self.scope, apply_cpu_profile=lambda _: self.fail('CPU profile applied'))):
            with self.assertRaisesRegex(self.scope['Unsafe'], 'Unsafe recovery path'):
                self.scope['main']()

    def test_profiles_leave_the_second_gpu_alone_unless_asked(self):
        state_dir = self.root / 'recovery'
        self.scope['STATE'] = state_dir / 'state.json'
        for profile in ('perf', 'balanced', 'save'):
            for flags, expected in (([], []), (['-a'], ['attach']), (['-d'], ['detach'])):
                calls = []
                with (self.subTest(profile=profile, flags=flags),
                      patch('sys.argv', [str(SCRIPT), profile, *flags]),
                      patch('os.geteuid', return_value=0),
                      patch('os.umask'),
                      patch.dict('os.environ'),
                      patch.dict(self.scope, check_state_path=lambda *_, **__: None,
                                 apply_cpu_profile=lambda _: None,
                                 gpu_limit_on=lambda _: None, gpu_limit_off=lambda _: None,
                                 attach_gpu=lambda _: calls.append('attach'),
                                 detach_gpu=lambda _: calls.append('detach'))):
                    self.scope['main']()
                    self.assertEqual(calls, expected)

    def request(self, argv, results):
        # Run main as a normal user. results: per unit, (systemctl exit code, text the service logs or None).
        log = self.root / 'run'
        log.mkdir(exist_ok=True)
        (log / 'power-save-save.log').write_text('old run\n')
        os.utime(log / 'power-save-save.log', (1, 1))
        started = []

        def systemctl(args, **_):
            self.assertEqual(args[:2], ['systemctl', 'start'])
            name = re.fullmatch(r'power-save@(\w+)\.service', args[2])[1]
            started.append(name)
            code, text = results[name]
            if text is not None:
                (log / f'power-save-{name}.log').write_text(text)
            return SimpleNamespace(returncode=code, stdout='', stderr='systemctl says no\n' if code else '')
        out, err = io.StringIO(), io.StringIO()
        with (patch('sys.argv', [str(SCRIPT), *argv]), patch('os.geteuid', return_value=1000),
              patch.dict('os.environ'), patch.dict(self.scope, LOGS=log),
              patch('subprocess.run', systemctl), redirect_stdout(out), redirect_stderr(err)):
            code = self.scope['main']()
        return code, started, out.getvalue(), err.getvalue()

    def test_a_normal_user_starts_the_service_and_sees_its_output(self):
        self.assertEqual(self.request(['save'], {'save': (0, 'CPU done\n')}), (0, ['save'], 'CPU done\n', ''))
        self.assertEqual(self.request(['perf', '-d'], {'perf': (0, 'a\n'), 'detach': (0, 'b\n')}),
                         (0, ['perf', 'detach'], 'a\nb\n', ''))

    def test_a_failed_service_shows_the_script_error(self):
        code, _, out, err = self.request(['detach'], {'detach': (1, 'ERROR: has clients\n')})
        self.assertEqual((code, out, err), (1, '', 'ERROR: has clients\n'))

    def test_a_service_that_never_ran_does_not_show_an_old_log(self):
        code, _, out, err = self.request(['save'], {'save': (5, None)})
        self.assertEqual((code, out), (1, ''))
        self.assertIn('systemctl says no', err)
        self.assertIn('install-power-save.sh', err)
        self.assertIn('power group', err)
        self.assertNotIn('old run', err)

    @unittest.skipUnless(shutil.which('node'), 'node runs the polkit rule')
    def test_polkit_rule_lets_only_the_group_start_the_five_actions(self):
        rule = SCRIPT.with_name('power-save.rules').read_text()
        units = 'org.freedesktop.systemd1.manage-units'
        member, admin = ['power'], ['sudo', 'powerdev', 'not-power']
        actions = ('perf', 'balanced', 'save', 'detach', 'attach')
        unit = 'power-save@save.service'
        cases = [
            *(([units, f'power-save@{a}.service', 'start', member], 'yes') for a in actions),
            # Outside the group: refused, with no password prompt, even for an administrator.
            *(([units, f'power-save@{a}.service', 'start', admin], 'no') for a in actions),
            ([units, unit, 'start', []], 'no'),
            ([units, unit, 'restart', admin], 'no'),
            # Not covered by the rule: the system default (administrator password) applies.
            ([units, unit, 'stop', member], None),
            ([units, 'power-save@status.service', 'start', member], None),
            ([units, 'power-save@save -a.service', 'start', member], None),
            ([units, unit + '\nx', 'start', member], None),
            ([units, 'xpower-save@save.service', 'start', member], None),
            ([units, 'ssh.service', 'start', member], None),
            ([units, 'ssh.service', 'start', admin], None),
            ([units, None, None, member], None),
            (['org.freedesktop.systemd1.manage-unit-files', unit, 'start', member], None),
        ]
        code = """let f, now; const polkit = {addRule: g => { f = g; }, Result: {YES: 'yes', NO: 'no'}, spawn: argv => {
  if (argv.join(' ') !== '/usr/bin/id -nG -- alice') throw new Error('unexpected ' + argv);
  return ['alice', ...now].join(' ') + '\\n'; }};
%s
// Groups come from the account as it is now; those of the calling process date from its login.
console.log(JSON.stringify(%s.map(([id, unit, verb, groups]) => { now = groups; return f(
  {id, lookup: k => ({unit, verb})[k] ?? undefined},
  {user: 'alice', isInGroup: g => !groups.includes(g)}) ?? null; })));"""
        run = subprocess.run(['node', '-e', code % (rule, json.dumps([c for c, _ in cases]))],
                             capture_output=True, text=True, check=True)
        for (case, expected), result in zip(cases, json.loads(run.stdout), strict=True):
            with self.subTest(case=case):
                self.assertEqual(result, expected)

    def test_unit_file_is_valid(self):
        unit = self.root / 'power-save@.service'
        # The installed command may not exist on this machine yet, so check with this script in its place.
        unit.write_text(SCRIPT.with_name('power-save@.service').read_text().replace('/usr/local/bin/power-save', str(SCRIPT)))
        run = subprocess.run(['systemd-analyze', 'verify', '--man=no', str(self.root / 'power-save@save.service')],
                             capture_output=True, text=True)
        self.assertEqual((run.returncode, run.stderr), (0, ''))

    def make_cpu_tree(self):
        cpu = self.root / 'cpu'
        (cpu / 'amd_pstate').mkdir(parents=True)
        (cpu / 'amd_pstate/status').write_text('active\n')
        (cpu / 'cpufreq').mkdir(parents=True)
        (cpu / 'cpufreq/boost').write_text('0\n')
        policy = cpu / 'cpufreq/policy0'
        policy.mkdir(parents=True)
        values = {'cpuinfo_min_freq': 416629, 'cpuinfo_max_freq': 5763360,
                  'scaling_min_freq': 416629, 'scaling_max_freq': 5763360,
                  'scaling_governor': 'powersave', 'energy_performance_preference': 'balance_power',
                  'boost': 0}
        for name, value in values.items():
            (policy / name).write_text(f'{value}\n')
        self.scope['CPU'] = cpu
        return policy

    def fake_powerprofilesctl(self, profile):
        return lambda *args: profile if args[1:] == ('get',) else ''

    def kernel_like_write(self, path, value):
        # Mirror the kernel: a scaling minimum above the maximum, or a maximum below the minimum, is rejected.
        policy = path.parent
        if path.name == 'scaling_min_freq' and int(value) > int((policy / 'scaling_max_freq').read_text()):
            raise OSError(22, 'Invalid argument')
        if path.name == 'scaling_max_freq' and int(value) < int((policy / 'scaling_min_freq').read_text()):
            raise OSError(22, 'Invalid argument')
        # A policy's boost is rejected, whatever the value, while the global switch is off.
        if path.name == 'boost' and policy.name.startswith('policy') and (policy.parent / 'boost').read_text().strip() == '0':
            raise OSError(22, 'Invalid argument')
        self.real_write(path, value)

    def kernel_like_powerprofilesctl(self, policy):
        # Mirror power-profiles-daemon: setting a profile writes boost to every policy.
        current = {}

        def run(*args):
            if args[1:] == ('get',):
                return current['profile']
            if args[1] == 'set':
                self.kernel_like_write(policy / 'boost', '0' if args[2] == 'power-saver' else '1')
                current['profile'] = args[2]
            return ''
        return run

    def test_profiles_apply_and_leave_the_daemon_usable_after_save_disabled_boost(self):
        policy = self.make_cpu_tree()
        self.real_write = self.scope['write']
        run = self.kernel_like_powerprofilesctl(policy)
        with patch.dict(self.scope, write=self.kernel_like_write, run=run):
            for command, boost in (('save', '0'), ('save', '0'), ('perf', '1'), ('save', '0'), ('balanced', '1')):
                self.scope['apply_cpu_profile'](command)
                self.assertEqual((policy / 'boost').read_text().strip(), boost)
                run('powerprofilesctl', 'set', 'balanced')  # GNOME's power menu does this.

    def test_status_reports_policy_boost_not_the_global_switch(self):
        self.make_cpu_tree()
        (self.scope['CPU'] / 'cpufreq/boost').write_text('1\n')
        output = io.StringIO()
        with patch.dict(self.scope, run=lambda *_: 'power-saver', FUNCTIONS={}), redirect_stdout(output):
            self.scope['status']()
        self.assertIn('CPU boost: off', output.getvalue())

    def test_performance_profile_pins_the_minimum_to_the_maximum_frequency(self):
        policy = self.make_cpu_tree()
        self.real_write = self.scope['write']
        with patch.dict(self.scope, write=self.kernel_like_write,
                        run=self.fake_powerprofilesctl('performance')):
            self.scope['apply_cpu_profile']('perf')
        self.assertEqual((policy / 'scaling_min_freq').read_text().strip(), '5763360')
        self.assertEqual((policy / 'scaling_max_freq').read_text().strip(), '5763360')

    def test_profiles_switch_both_ways_without_breaking_min_max_order(self):
        # Characterization guard for the write order: red not observed.
        policy = self.make_cpu_tree()
        self.real_write = self.scope['write']
        with patch.dict(self.scope, write=self.kernel_like_write):
            with patch.dict(self.scope, run=self.fake_powerprofilesctl('power-saver')):
                self.scope['apply_cpu_profile']('save')
            self.assertEqual((policy / 'scaling_max_freq').read_text().strip(), '2000000')
            with patch.dict(self.scope, run=self.fake_powerprofilesctl('performance')):
                self.scope['apply_cpu_profile']('perf')
            self.assertEqual((policy / 'scaling_min_freq').read_text().strip(), '5763360')
            with patch.dict(self.scope, run=self.fake_powerprofilesctl('power-saver')):
                self.scope['apply_cpu_profile']('save')
            self.assertEqual((policy / 'scaling_min_freq').read_text().strip(), '416629')
            self.assertEqual((policy / 'scaling_max_freq').read_text().strip(), '2000000')

    def test_recovery_state_accepts_saved_script_format(self):
        state = {
            'gpu_limit': {'uuid': 'GPU-12345678-1234-1234-1234-123456789abc', 'watts': 350.0},
            'detached_gpu': {
                bdf: {'driver': driver, 'override': '', 'control': 'auto'}
                for bdf, driver in zip(self.scope['FUNCTIONS'], ('nvidia', 'snd_hda_intel'))
            },
        }
        self.scope['STATE'].write_text(json.dumps(state))
        self.assertEqual(self.scope['load_state'](), state)


if __name__ == '__main__':
    unittest.main()
