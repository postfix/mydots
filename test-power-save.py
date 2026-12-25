from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import runpy
import stat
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
