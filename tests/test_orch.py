import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / '.apm/skills/orch/scripts'))
import orch


class OrchTests(unittest.TestCase):
    def test_defaults(self):
        c = orch.config(ROOT / '.apm/skills/orch/defaults.toml')
        self.assertEqual(c['classes']['ops']['executor'], 'codex')
        self.assertEqual(c['executors']['claude']['limit'], 2)

    def test_mode_indicator_excludes_history_and_prompt(self):
        marker = orch.config(ROOT / '.apm/skills/orch/defaults.toml')['presets']['codex']['plan']['after_start'][0]['expect']
        self.assertFalse(orch.indicated('Plan mode\n\n› /plan\n  gpt · 100% left', marker))
        self.assertTrue(orch.indicated('› Type a message\n\n  Plan mode (shift+tab to cycle)', marker))

    def test_parent_required(self):
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(ValueError):
            orch.parent_id()


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        import argparse
        import tempfile
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.args = argparse.Namespace(task='ci', report=False, incomplete=False)
        self.config = orch.config(ROOT / '.apm/skills/orch/defaults.toml')

    def test_idle_without_new_turn_preserves_agent(self):
        path = self.directory / 'ci.json'
        orch.write_json(path, {'task': 'ci', 'phase': 'assigned', 'terminal': 't2',
                               'delivery': {'turn': 3}})
        terminal = {'state': 'live', 'status': {'state': 'idle'}, 'turn': 3}
        with patch.object(orch, 'owned', return_value=terminal), patch.object(orch, 'finish') as finish:
            self.assertFalse(orch.collect(self.args, self.directory, 't1')['collected'])
            finish.assert_not_called()

    def test_retry_after_cleanup_interruption_preserves_receipt(self):
        import json
        path = self.directory / 'ci.json'
        orch.write_json(path, {'task':'ci','phase':'assigned','terminal':'t2'})
        t = {'state':'live','status':{'state':'done'},'turn':1}
        with patch.object(orch, 'owned', return_value=t), patch.object(orch, 'screen_text', return_value='Answer 42') as read:
            with patch.object(orch, 'finish', side_effect=OSError('interrupted')), self.assertRaises(OSError):
                orch.collect(self.args, self.directory, 't1')
            saved = json.loads(path.read_text())
            self.assertEqual(saved['phase'], 'saved')
            self.assertEqual(json.loads(Path(saved['receipt']).read_text())['screen'], 'Answer 42')
            with patch.object(orch, 'finish') as finish:
                self.assertEqual(orch.collect(self.args, self.directory, 't1')['phase'], 'closed')
                finish.assert_called_once_with('t2')
            read.assert_called_once()

    def test_foreign_terminal_is_never_closed(self):
        orch.write_json(self.directory/'ci.json', {'task':'ci','phase':'assigned','terminal':'t2'})
        with patch.object(orch, 'hc', return_value={'parent':'t3'}), patch.object(orch, 'finish') as finish:
            with self.assertRaisesRegex(ValueError, 'ownership'):
                orch.collect(self.args, self.directory, 't1')
            finish.assert_not_called()

    def test_failed_mode_verification_never_delivers_task(self):
        import io
        from argparse import Namespace
        args = Namespace(route='ops', preset='plan', task='ci', cwd=str(self.directory))
        with (patch.object(orch.sys,'stdin',io.StringIO('test assignment')),
              patch.object(orch,'records',return_value=[]),
              patch.object(orch,'available',return_value={'codex':True}),
              patch.object(orch,'hc',return_value={'address':'t2'}) as core,
              patch.object(orch,'prepare',side_effect=ValueError('mode mismatch')),
              patch.object(orch,'screen_text',return_value='no mode'),
              patch.object(orch,'finish') as finish,
              patch.object(orch,'send_ready') as send):
            self.assertEqual(orch.start(args,self.config,self.directory,'t1')['phase'], 'setup_failed')
            self.assertNotIn('test assignment',' '.join(core.call_args.args))
            send.assert_not_called()
            finish.assert_called_once_with('t2')

    def test_queued_route_keeps_executor_and_model(self):
        import io
        from argparse import Namespace
        args=Namespace(route='review',preset=None,task='ci',cwd=str(self.directory))
        with (patch.object(orch.sys,'stdin',io.StringIO('Review')),
              patch.object(orch,'available',return_value={'claude':True}),
              patch.object(orch,'records',return_value=[{'name':'orch-claude-1'},{'name':'orch-claude-2'}]),
              patch.object(orch,'hc') as core):
            result=orch.start(args,self.config,self.directory,'t1')
            self.assertEqual(result,{'phase':'waiting','executor':'claude'})
            core.assert_not_called()
