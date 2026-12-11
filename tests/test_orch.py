import os
import sys
import unittest
from argparse import Namespace
from io import StringIO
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

    def dispatch(self, task, body, route=None, retry_unstarted=False):
        args = Namespace(action="dispatch", task=task, cwd=str(self.directory), route=route,
                         preset=None, retry_unstarted=retry_unstarted)
        with patch.object(orch.sys, "stdin", StringIO(body)):
            return orch.start(args, self.config, self.directory, "t1")

    def interrupt_launch(self):
        with (patch.object(orch, "available", return_value={"codex": True}),
              patch.object(orch, "hc", side_effect=InterruptedError),
              self.assertRaises(InterruptedError)):
            self.dispatch("ci", "Check CI", "ops")
        self.assertEqual(orch.read_record(self.directory / "ci.json")["phase"], "launching")

    def test_confirmed_absent_launch_retries_once_under_original_id(self):
        self.interrupt_launch()
        foreign = {"parent": "t9", "address": "t8"}
        with (patch.object(orch, "records", return_value=[foreign]) as lookup,
              patch.object(orch, "available", return_value={"codex": True}),
              patch.object(orch, "hc", return_value={"address": "t2"}) as core):
            unresolved = self.dispatch("ci", "Check CI", "ops")
            self.assertEqual(unresolved["phase"], "launching")
            self.assertIn("--retry-unstarted", unresolved["reason"])
            core.assert_not_called()
            with self.assertRaisesRegex(ValueError, "different assignment"):
                self.dispatch("ci", "Other body", "ops", retry_unstarted=True)
            recovered = self.dispatch("ci", "Check CI", "ops", retry_unstarted=True)
            self.assertEqual((recovered["phase"], recovered["terminal"]), ("assigned", "t2"))
            self.assertEqual(self.dispatch("ci", "Check CI", "ops", retry_unstarted=True), recovered)
            core.assert_called_once()
            self.assertEqual(lookup.call_count, 2)
            lookup.assert_called_with(task="ci", all_states=True)

    def test_late_multiple_or_unreadable_matches_prevent_relaunch(self):
        with patch.object(orch, "hc") as core, self.assertRaisesRegex(ValueError, "No previous launch"):
            self.dispatch("typo", "Check CI", "ops", retry_unstarted=True)
        core.assert_not_called()
        self.interrupt_launch()
        terminal = {"parent": "t1", "address": "t2", "state": "finished"}
        with (patch.object(orch, "records", side_effect=[
                  OSError("Core unavailable"), [terminal, dict(terminal, address="t3")], [terminal]]),
              patch.object(orch, "hc") as core):
            with self.assertRaisesRegex(OSError, "Core unavailable"):
                self.dispatch("ci", "Check CI", "ops", retry_unstarted=True)
            ambiguous = self.dispatch("ci", "Check CI", "ops", retry_unstarted=True)
            self.assertIn("t3", ambiguous["reason"])
            found = self.dispatch("ci", "Check CI", "ops", retry_unstarted=True)
            self.assertEqual((found["phase"], found["terminal"]), ("inspect", "t2"))
            core.assert_not_called()

    def test_topic_mention_is_not_an_instruction_to_launch_ops(self):
        body = "Исправь расчёт статуса pipeline в обработчике. Верни патч и результат теста."
        with (patch.object(orch, "available", return_value={"claude": True, "codex": True}),
              patch.object(orch, "hc", return_value={"address": "t2"}) as core):
            for keywords in (self.config["classes"]["ops"]["keywords"], ["pipeline"]):
                self.config["classes"]["ops"]["keywords"] = keywords
                result = self.dispatch("change", body)
                self.assertEqual(result["phase"], "choose_class")
                self.assertIn("implement", result["routes"])
                core.assert_not_called()
            incidental = self.dispatch("change", "Поправь отображение меток «ревью» и «pipeline» в редакторе.")
            self.assertIn("implement", incidental["routes"])
            core.assert_not_called()
            self.assertEqual(self.dispatch("change", body, "implement")["executor"], "claude")
            self.assertIn("orch.class=implement", core.call_args.args)

    def test_action_at_start_can_route_pipeline_check(self):
        with (patch.object(orch, "available", return_value={"codex": True}),
              patch.object(orch, "hc", return_value={"address": "t2"}) as core):
            self.assertEqual(self.dispatch("ci", "Проверь pipeline текущего коммита")["executor"], "codex")
            self.assertIn("orch.class=ops", core.call_args.args)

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
        import subprocess
        import json
        conflict = orch.CoreError(subprocess.CompletedProcess([], 1, stderr=json.dumps(
            {"error": {"kind": "name_taken", "message": "occupied"}})))
        occupied = {"state": "live", "labels": {"orch.managed": "1"}}
        with (patch.object(orch.sys, "stdin", io.StringIO("Review")),
              patch.object(orch, "available", return_value={"claude": True}),
              patch.object(orch, "hc", side_effect=[conflict, occupied, conflict, occupied]) as core):
            result = orch.start(args, self.config, self.directory, "t1")
            self.assertEqual(result, {"phase": "waiting", "executor": "claude"})
            for call in core.call_args_list[::2]:
                self.assertIn("opus", call.args)
            self.assertFalse((self.directory / "ci.json").exists())

    def test_background_setup_is_joinable_and_delivers_once(self):
        import argparse
        import io
        args = argparse.Namespace(action="dispatch", route="ops", preset="plan", task="ci", cwd=str(self.directory))
        with (patch.object(orch.sys, "stdin", io.StringIO("read the logs")),
              patch.object(orch, "available", return_value={"codex": True}),
              patch.object(orch, "hc", return_value={"address": "t2"}) as core,
              patch.object(orch.subprocess, "Popen") as spawn,
              patch.object(orch, "prepare", return_value=True) as prepare,
              patch.object(orch, "send_ready", return_value={"turn": 0}) as send,
              patch.object(orch, "owned")):
            result = orch.start(args, self.config, self.directory, "t1")
            self.assertEqual(result["phase"], "preparing")
            self.assertEqual(result["terminal"], "t2")
            self.assertNotIn("read the logs", " ".join(core.call_args.args))
            prepare.assert_not_called()
            self.assertTrue(spawn.call_args.kwargs["start_new_session"])
            self.assertEqual(orch.resume_setup("ci", self.directory, "t1")["phase"], "assigned")
            self.assertEqual(orch.resume_setup("ci", self.directory, "t1")["phase"], "assigned")
            prepare.assert_called_once()
            send.assert_called_once()
            self.assertIn("read the logs", send.call_args.args[1])
            self.assertNotIn("setup", orch.read_record(self.directory / "ci.json"))

    def test_custom_executor_uses_configured_prompt_flag(self):
        import argparse
        import io
        self.config["executors"]["custom"] = {"command": ["custom"], "limit": 1,
                                             "prompt_args": ["--prompt", "{task}"]}
        args = argparse.Namespace(action="dispatch", executor="custom", route=None, preset=None,
                                  task="ci", cwd=str(self.directory))
        with (patch.object(orch.sys, "stdin", io.StringIO("inspect log")),
              patch.object(orch, "available", return_value={"custom": True}),
              patch.object(orch, "hc", return_value={"address": "t2"}) as core):
            self.assertEqual(orch.start(args, self.config, self.directory, "t1")["phase"], "assigned")
            core.assert_called_once()
            self.assertEqual(core.call_args.args[-3:-1], ("custom", "--prompt"))
            self.assertIn("inspect log", core.call_args.args[-1])

    def test_text_routing_uses_config_not_executor_names(self):
        import argparse
        import io
        args = argparse.Namespace(action="dispatch", route=None, preset=None, task="ci", cwd=str(self.directory))
        self.config["classes"]["custom_check"] = {
            "intent": "Collect a diagnostic", "executor": "codex", "keywords": ["trace request"]}
        with (patch.object(orch.sys, "stdin", io.StringIO("TRACE request 42")),
              patch.object(orch, "available", return_value={"codex": True}),
              patch.object(orch, "hc", return_value={"address": "t2"}) as core):
            self.assertEqual(orch.start(args, self.config, self.directory, "t1")["phase"], "assigned")
            self.assertIn("orch.class=custom_check", core.call_args.args)
        for text in ("Read this", "code review and собери логи"):
            with patch.object(orch.sys, "stdin", io.StringIO(text)), patch.object(orch, "hc") as core:
                self.assertEqual(orch.start(args, self.config, self.directory, "t1")["phase"], "choose_class")
                core.assert_not_called()
