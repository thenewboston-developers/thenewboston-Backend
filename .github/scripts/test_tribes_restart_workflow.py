"""Exercise the actual dispatch scripts without connecting to production."""

import base64
import contextlib
import io
import json
import os
import subprocess
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

WORKFLOW = Path(__file__).resolve().parents[1] / 'workflows' / 'tribes-playtest-restart.yml'
SCRIPT = textwrap.dedent(WORKFLOW.read_text().split('        run: |\n')[1])
ENCODER = SCRIPT.split("<<'PY'\n")[1].split('\nPY')[0]
REMOTE = SCRIPT.split("<<'PY'\n")[2].split('\nPY')[0]
KEY = '5912d49b-c1a9-4ac1-9375-9c37bda4a6f8'


class RestartWorkflowTests(unittest.TestCase):
    def config(self, **values):
        env = {'RESTART_DATE': '2026-11-30', 'OPERATION_KEY': KEY, 'APPLY': 'false', 'EXPECTED_SHA': 'a' * 40}
        env.update(values)
        output = io.StringIO()
        with patch.dict(os.environ, env), contextlib.redirect_stdout(output):
            exec(compile(ENCODER, 'restart-config', 'exec'), {})
        return output.getvalue().strip()

    def remote(self, config, deployed=None, failure=None):
        with (
            patch.dict(os.environ, {'RESTART_CONFIG': config}),
            patch('subprocess.check_output', return_value=(deployed or 'a' * 40) + '\n'),
            patch('subprocess.run', side_effect=failure) as run,
        ):
            exec(compile(REMOTE, 'restart-remote', 'exec'), {})
        return run

    def test_preview_is_default_and_never_passes_apply(self):
        run = self.remote(self.config())
        self.assertEqual(run.call_count, 2)
        command = run.call_args_list[0].args[0]
        self.assertNotIn('--apply', command)
        self.assertEqual(
            command[command.index('--tournament') : command.index('--start-date')],
            ['--tournament', '1', '--tournament', '2'],
        )
        self.assertEqual(run.call_args_list[0].kwargs['stdin'], subprocess.DEVNULL)
        self.assertEqual(run.call_args_list[1].args[0][-1], 'verify_tribes')

    def test_apply_is_explicit_and_uses_the_validated_operation(self):
        config = self.config(APPLY='true')
        self.assertTrue(json.loads(base64.b64decode(config))['apply'])
        command = self.remote(config).call_args_list[0].args[0]
        self.assertIn('--apply', command)
        self.assertEqual(command[command.index('--operation-key') + 1], KEY)

    def test_inputs_cannot_inject_shell_commands(self):
        for values in [
            {'RESTART_DATE': '2026-11-30; touch /tmp/unexpected'},
            {'OPERATION_KEY': '$(touch /tmp/unexpected)'},
        ]:
            with self.subTest(values=values), self.assertRaises(ValueError):
                self.config(**values)

    def test_unexpected_deployed_commit_blocks_every_mutation(self):
        with patch('subprocess.run') as run, self.assertRaises(SystemExit):
            self.remote(self.config(), deployed='b' * 40)
        run.assert_not_called()

    def test_failed_restart_stops_the_workflow(self):
        with self.assertRaises(subprocess.CalledProcessError):
            self.remote(self.config(APPLY='true'), failure=subprocess.CalledProcessError(1, 'restart'))
