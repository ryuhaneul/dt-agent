"""Saved onboarding settings survive reruns; credentials are synthetic."""
from __future__ import annotations

import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location('onboard_preservation_test', ROOT / 'scripts/onboard.py')
ONBOARD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ONBOARD)


class OnboardPreservationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='ductorverify-preserve-')
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name) / 'repo'
        (self.repo / 'scripts').mkdir(parents=True)
        shutil.copy2(ROOT / 'scripts/onboard.py', self.repo / 'scripts/onboard.py')
        shutil.copy2(ROOT / 'config.example.json', self.repo / 'config.example.json')
        shutil.copytree(ROOT / 'ductor_bot/i18n', self.repo / 'ductor_bot/i18n')
        for filename in ('__init__.py', 'home.py'):
            shutil.copy2(ROOT / 'ductor_bot' / filename, self.repo / 'ductor_bot' / filename)
        shutil.copytree(ROOT / 'scripts/onboard_i18n', self.repo / 'scripts/onboard_i18n')
        self.home = Path(temp.name) / 'home'
        self.path = self.home / 'config/config.json'
        self.path.parent.mkdir(parents=True)
        self.saved = {
            'telegram_token': '123:SYNTHETIC', 'allowed_user_ids': [321],
            'allowed_group_ids': [-10042], 'language': 'ko', 'user_timezone': 'Asia/Seoul',
            'provider': 'codex', 'model': 'custom-model', 'transport': 'telegram',
            'transports': ['telegram'], 'custom': {'keep': [1, 2]},
            'heartbeat': {'enabled': False, 'interval_minutes': 77, 'quiet_start': 2,
                          'group_targets': [{'chat_id': -10042, 'topic_id': 9}], 'custom': 42},
            'api': {'enabled': True, 'token': 'SYNTHETIC_API', 'port': 9001, 'chat_id': 444},
            'webhooks': {'enabled': True, 'token': 'SYNTHETIC_WEBHOOK', 'host': '192.0.2.1'},
        }
        self.save()
        environment = {k: v for k, v in os.environ.items()
                       if not k.startswith(('ONBOARD_', 'DUCTOR_'))
                       and k not in {'LC_ALL', 'LC_MESSAGES', 'LANG'}}
        env_patch = patch.dict(os.environ, environment, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        repo_patch = patch.object(ONBOARD, 'REPO', self.repo)
        repo_patch.start()
        self.addCleanup(repo_patch.stop)

    def save(self):
        self.path.write_text(json.dumps(self.saved))

    def collect(self, *options, interactive=False):
        args = ONBOARD.parser().parse_args(['--home', str(self.home), '--force',
                                          *([] if interactive else ['--no-prompt']), *options])
        with patch.object(sys.stdin, 'isatty', return_value=interactive), patch.object(
            sys.stdout, 'isatty', return_value=interactive,
        ):
            return ONBOARD.collect(args)[1]

    def assert_saved(self, config, saved):
        for key, value in saved.items():
            if isinstance(value, dict):
                self.assert_saved(config[key], value)
            else:
                self.assertEqual(config[key], value, key)

    def test_force_rerun_preserves_values_and_fills_missing_defaults(self):
        result = subprocess.run([sys.executable, str(self.repo / 'scripts/onboard.py'),
                                 '--no-prompt', '--home', str(self.home), '--force'],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        config = json.loads(self.path.read_text())
        self.assert_saved(config, self.saved)
        self.assertTrue(config['heartbeat']['auto_targets'])
        self.assertEqual(config['api']['host'], '0.0.0.0')
        self.assertEqual(config['log_level'], 'INFO')
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        for secret in ('123:SYNTHETIC', 'SYNTHETIC_API', 'SYNTHETIC_WEBHOOK'):
            self.assertNotIn(secret, result.stdout + result.stderr)

    def test_explicit_options_change_only_selected_config_values(self):
        config = self.collect('--language', 'en', '--allowed-users', '999',
                              '--allowed-groups=', '--no-api')
        expected = dict(self.saved, language='en', allowed_user_ids=[999], allowed_group_ids=[])
        expected['api'] = dict(self.saved['api'], enabled=False)
        self.assert_saved(config, expected)

    def test_environment_groups_and_cli_precedence(self):
        with patch.dict(os.environ, {'ONBOARD_ALLOWED_GROUPS': '-10099', 'ONBOARD_LANGUAGE': 'fr'}):
            self.assertEqual(self.collect()['allowed_group_ids'], [-10099])
            self.assertEqual(self.collect()['language'], 'fr')
            self.assertEqual(self.collect('--allowed-groups=-10077')['allowed_group_ids'], [-10077])

    def test_interactive_enter_keeps_saved_defaults_and_hides_token(self):
        with patch('builtins.input', return_value='') as inputs, patch.object(
            ONBOARD.getpass, 'getpass', return_value='',
        ) as hidden:
            config = self.collect(interactive=True)
        self.assert_saved(config, self.saved)
        prompts = '\n'.join(call.args[0] for call in inputs.call_args_list)
        self.assertIn('[321]', prompts)
        self.assertIn('[Asia/Seoul]', prompts)
        self.assertIn('[ko]', prompts)
        self.assertIn('[y]', prompts)
        self.assertNotIn('group', prompts.lower())
        self.assertNotIn(self.saved['telegram_token'], hidden.call_args.args[0])

    def test_interactive_answers_replace_only_asked_fields(self):
        answers = iter(['888', 'UTC', 'en', '', 'N', 'N', '127.0.0.1'])
        with patch('builtins.input', side_effect=lambda _: next(answers)), patch.object(
            ONBOARD.getpass, 'getpass', return_value='456:SYNTHETIC_NEW',
        ):
            config = self.collect(interactive=True)
        self.assertEqual(config['allowed_user_ids'], [888])
        self.assertEqual(config['telegram_token'], '456:SYNTHETIC_NEW')
        self.assertEqual(config['allowed_group_ids'], [-10042])
        self.assertEqual(config['heartbeat']['interval_minutes'], 77)

    def test_saved_transport_credentials_and_custom_options_survive(self):
        self.saved['transports'] = ['telegram', 'matrix', 'slack']
        self.saved['matrix'] = {
            'homeserver': 'https://matrix.invalid', 'user_id': '@bot:invalid',
            'password': 'SYNTHETIC_MATRIX', 'allowed_rooms': ['!saved:invalid'],
            'store_path': 'custom-store', 'custom': 7,
        }
        self.saved['slack'] = {
            'bot_token': 'SYNTHETIC_SLACK_BOT', 'app_token': 'SYNTHETIC_SLACK_APP',
            'allowed_channels': ['C_SAVED'], 'custom': 8,
        }
        self.save()
        self.assert_saved(self.collect(), self.saved)
        self.assert_saved(self.collect('--transport', 'none'), dict(self.saved, transports=['telegram']))

    def test_interactive_enter_does_not_add_telegram_to_matrix_only_config(self):
        self.saved['transport'] = 'matrix'
        self.saved['transports'] = ['matrix']
        self.saved['matrix'] = {
            'homeserver': 'https://matrix.invalid', 'user_id': '@bot:invalid',
            'password': 'SYNTHETIC_MATRIX', 'allowed_rooms': ['!saved:invalid'],
        }
        self.save()
        with patch('builtins.input', return_value=''), patch.object(
            ONBOARD.getpass, 'getpass', return_value='',
        ):
            self.assert_saved(self.collect(interactive=True), self.saved)

    def test_missing_defaults_never_replace_false_empty_or_custom_values(self):
        config = {'flag': False, 'items': [], 'text': '', 'nil': None,
                  'nested': {'port': 9001, 'custom': [1]}}
        defaults = {'flag': True, 'items': [2], 'text': 'default', 'nil': 'default',
                    'nested': {'port': 8741, 'new': True}, 'added': 0}
        ONBOARD.fill_missing(config, defaults)
        self.assertEqual(config, {'flag': False, 'items': [], 'text': '', 'nil': None,
                                 'nested': {'port': 9001, 'custom': [1], 'new': True}, 'added': 0})

    def test_unreadable_saved_json_error_does_not_repeat_contents(self):
        self.path.write_text('{SYNTHETIC_PRIVATE_INVALID')
        with self.assertRaises(ONBOARD.InputError) as raised:
            self.collect()
        self.assertEqual(str(raised.exception), 'existing config.json must be a readable JSON object')

    def test_new_installation_still_requires_token_and_users(self):
        self.path.unlink()
        with self.assertRaisesRegex(ONBOARD.InputError, 'Telegram token file is required'):
            self.collect()
        token_file = self.home / 'token'
        token_file.write_text('123:SYNTHETIC')
        config = self.collect('--telegram-token-file', str(token_file), '--allowed-users', '321')
        self.assertEqual(config['allowed_group_ids'], [])
        self.assertEqual(config['heartbeat']['group_targets'], [])
        self.assertFalse(config['webhooks']['enabled'])
        self.assertEqual(config['matrix']['password'], '')

    # Claude Code auto memory: only a new install gets the build-argument line.

    def onboard(self, *options):
        return subprocess.run([sys.executable, str(self.repo / 'scripts/onboard.py'),
                               '--no-prompt', '--home', str(self.home), *options],
                              capture_output=True, text=True)

    def first_run_options(self):
        token_file = self.home / 'token'
        token_file.write_text('123:SYNTHETIC')
        return ('--telegram-token-file', str(token_file), '--allowed-users', '321')

    def complete_saved_config(self):
        # A rerun without --force keeps config.json as it is, so it must already hold every default.
        self.assertEqual(self.onboard('--force').returncode, 0)
        (self.repo / '.env').unlink()

    def root_env_after(self, *options):
        result = self.onboard(*options)
        self.assertEqual(result.returncode, 0, result.stderr)
        return (self.repo / '.env').read_text()

    def test_auto_memory_is_off_on_a_new_install(self):
        self.path.unlink()
        self.assertIn('DUCTOR_CLAUDE_AUTO_MEMORY="off"\n',
                      self.root_env_after(*self.first_run_options()).splitlines(keepends=True))

    def test_auto_memory_rerun_without_force_leaves_root_env_untouched(self):
        self.complete_saved_config()
        body = 'DUCTOR_HOME="/synthetic"\nDUCTOR_EXTRAS=""\n'
        (self.repo / '.env').write_text(body)
        self.assertEqual(self.root_env_after(), body)

    def test_auto_memory_is_not_set_for_an_existing_home_in_a_new_repository(self):
        self.complete_saved_config()
        self.assertNotIn('DUCTOR_CLAUDE_AUTO_MEMORY', self.root_env_after())

    def test_auto_memory_force_rerun_keeps_an_existing_line_as_written(self):
        (self.repo / '.env').write_text('DUCTOR_HOME="/synthetic"\nDUCTOR_CLAUDE_AUTO_MEMORY=off\n')
        lines = self.root_env_after('--force').splitlines()
        self.assertEqual([line for line in lines if 'AUTO_MEMORY' in line],
                         ['DUCTOR_CLAUDE_AUTO_MEMORY=off'])
        self.assertIn(f'DUCTOR_HOME={json.dumps(str(self.home))}', lines)

    def test_auto_memory_force_rerun_reads_statements_the_way_compose_does(self):
        key = 'DUCTOR_CLAUDE_AUTO_MEMORY'
        for body, kept in (
            (f'export {key}=off\n', [f'export {key}=off']),
            (f'{key}: off\n', [f'{key}: off']),
            (f'OTHER="first\n{key}=off\n"\n', []),
            (f'{key}=off\n{key}\n', [f'{key}=off', key]),
        ):
            with self.subTest(body=body):
                (self.repo / '.env').write_text(body)
                lines = self.root_env_after('--force').splitlines()
                self.assertEqual([line for line in lines if key in line], kept)
                self.assertFalse([line for line in lines if 'OTHER' in line or line == '"'])

    def test_auto_memory_force_rerun_reads_past_a_byte_order_mark_and_stray_bytes(self):
        key = b'DUCTOR_CLAUDE_AUTO_MEMORY'
        for body in (b'\xef\xbb\xbf' + key + b'=off\n', b'# caf\xe9\n' + key + b'=off\n'):
            with self.subTest(body=body):
                (self.repo / '.env').write_bytes(body)
                self.assertIn(key.decode() + '=off', self.root_env_after('--force').splitlines())

    def test_env_statement_follows_compose_statement_rules(self):
        key = 'KEY'
        for name, text, expected in (
            ('plain', 'A=1\nKEY=off\nB=2\n', 'KEY=off\n'),
            ('quoted', 'KEY="off"\n', 'KEY="off"\n'),
            ('export', 'export KEY=off\n', 'export KEY=off\n'),
            ('colon', 'KEY: off\n', 'KEY: off\n'),
            ('inherited', 'A=1\nKEY\nB=2\n', 'KEY\n'),
            ('inherited at the end', 'A=1\nKEY', 'KEY\n'),
            ('empty value', 'KEY=\nB=2\n', 'KEY=\n'),
            ('every statement', 'KEY=off\nA=1\nKEY=\n', 'KEY=off\nKEY=\n'),
            ('inherited after a value', 'KEY=off\nKEY\n', 'KEY=off\nKEY\n'),
            ('inline comment', 'KEY=off # note\n', 'KEY=off # note\n'),
            ('after a closing quote', 'A="x" KEY=off\n', 'KEY=off\n'),
            ('after a value over two lines', 'A="x\ny"\nKEY=off\n', 'KEY=off\n'),
            ('no final line break', 'KEY=off', 'KEY=off\n'),
            ('before an empty key', 'KEY=off\n=x\nB=2\n', 'KEY=off\n'),
            ('before export alone', 'KEY=off\nexport\nB=2\n', 'KEY=off\n'),
            ('after export alone at the end', 'KEY=off\nexport ', 'KEY=off\n'),
            ('comment', '# KEY=off\n', ''),
            ('inside a double-quoted value', 'A="first\nKEY=off\n"\nB=2\n', ''),
            ('inside a single-quoted value', "A='first\nKEY=off\n'\n", ''),
            ('after an escaped quote', 'A="a\\"\nKEY=off\n"\n', ''),
            ('longer key names', 'KEY_X=off\nX_KEY=off\n', ''),
            ('unterminated quote', 'KEY=off\nA="open\n', ''),
            ('unexpected character', 'KEY=off\nA$=1\n', ''),
            ('space inside a key', 'KEY=off\nA B=1\n', ''),
            ('empty file', '', ''),
        ):
            with self.subTest(name):
                self.assertEqual(ONBOARD.env_statement(text, key), expected)

    def test_auto_memory_force_rerun_does_not_add_a_missing_line(self):
        (self.repo / '.env').write_text('DUCTOR_HOME="/synthetic"\n')
        self.assertNotIn('DUCTOR_CLAUDE_AUTO_MEMORY', self.root_env_after('--force'))

    def test_auto_memory_is_not_set_when_the_saved_config_is_an_empty_object(self):
        self.path.write_text('{}')
        self.assertNotIn('DUCTOR_CLAUDE_AUTO_MEMORY',
                         self.root_env_after('--force', *self.first_run_options()))

    def test_auto_memory_is_not_set_when_the_saved_config_is_a_replaced_symlink(self):
        elsewhere = self.home / 'elsewhere.json'
        self.path.rename(elsewhere)
        self.path.symlink_to(elsewhere)
        self.assertNotIn('DUCTOR_CLAUDE_AUTO_MEMORY',
                         self.root_env_after('--force', *self.first_run_options()))
        self.assertFalse(self.path.is_symlink())


if __name__ == '__main__':
    unittest.main()
