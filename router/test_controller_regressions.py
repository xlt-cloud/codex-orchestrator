"""Controller failure and ownership regressions using temporary router copies."""
import json
import socket
import subprocess
import tomllib
import unittest
from pathlib import Path
if __package__:
    from . import test_orchestrator_router as fixtures
else:
    import test_orchestrator_router as fixtures


class ControllerRegressions(unittest.TestCase):
    setUp = fixtures.ControllerTests.setUp
    cleanup_router = fixtures.ControllerTests.cleanup_router

    def ctl(self, *args, expected=0):
        result = subprocess.run([*self.argv, *args], capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def test_missing_cache_preserves_catalog(self):
        self.ctl("sync-catalog")
        catalog = self.home / "orchestrator_catalog.json"
        original = catalog.read_bytes()
        (self.home / "models_cache.json").unlink()
        self.ctl("sync-catalog", expected=1)
        self.assertEqual(catalog.read_bytes(), original)

    def test_provider_conflict_preserves_catalog(self):
        catalog = self.home / "orchestrator_catalog.json"
        catalog.write_bytes(b"original catalog")
        self.path.write_text('[model_providers.orchestrator_local]\nbase_url = "bad"\n')
        self.ctl("enable", expected=1)
        self.assertEqual(catalog.read_bytes(), b"original catalog")

    def test_start_failure_preserves_previous_state_and_catalog(self):
        catalog = self.home / "orchestrator_catalog.json"
        state = self.home / "orchestrator-router.prev-state.json"
        catalog.write_bytes(b"original catalog")
        state.write_bytes(b'{"model": "saved model"}')
        script = Path(self.argv[1])
        script.write_text(script.read_text().replace("cmd_start() {", "cmd_start() {\n  exit 1"))
        self.ctl("enable", expected=1)
        self.assertFalse(self.path.exists())
        self.assertEqual(catalog.read_bytes(), b"original catalog")
        self.assertEqual(state.read_bytes(), b'{"model": "saved model"}')
        self.assertFalse(self.pid.exists())

    def test_enable_rejects_symlink_without_replacing_it(self):
        original = self.home / "config-target.toml"
        original.write_text('model = "start"\n')
        self.path.symlink_to(original)
        self.ctl("enable", expected=1)
        self.assertTrue(self.path.is_symlink())
        self.assertEqual(original.read_text(), 'model = "start"\n')

    def test_reject_multiple_commands_and_empty_home(self):
        self.ctl("start", "sync-catalog", expected=1)
        self.ctl("--codex-home", "", "sync-catalog", expected=1)

    def test_custom_slug_and_stale_models(self):
        config = Path(self.argv[1]).parents[1] / "router/router_config.json"
        settings = json.loads(config.read_text())
        settings["virtual_model_slug"] = "custom-orchestrator"
        config.write_text(json.dumps(settings))
        self.ctl("enable")
        settings["planner_model"] = "new-planner"
        config.write_text(json.dumps(settings))
        result = self.ctl("enable", expected=1)
        self.assertIn("restart", result.stderr)

    def test_disable_restores_original_model_after_selecting_pair(self):
        settings_path = Path(self.argv[1]).parents[1] / "router/router_config.json"
        settings = json.loads(settings_path.read_text())
        alias = "orchestrator-test-sol-astra"
        pair = [settings["executor_model"], settings["planner_model"]]
        settings["model_pairs"] = {alias: pair}
        settings_path.write_text(json.dumps(settings))
        original = 'model = "start"\nSKY_AUDIO_MODEL_ALLOWLIST = ["other"]\n'
        self.path.write_text(original)
        self.ctl("enable")
        catalog = json.loads((self.home / "orchestrator_catalog.json").read_text())
        self.assertIn(alias, {model["slug"] for model in catalog["models"]})
        active = self.path.read_text().replace('model = "start"', f'model = "{alias}"')
        self.path.write_text(active)
        self.ctl("enable")
        self.assertEqual(tomllib.loads(self.path.read_text())["SKY_AUDIO_MODEL_ALLOWLIST"],
                         ["other", settings["virtual_model_slug"]])

        settings["model_pairs"][alias] = pair[::-1]
        settings_path.write_text(json.dumps(settings))
        stale = self.ctl("enable", expected=1)
        self.assertIn("restart", stale.stderr)
        self.ctl("restart")
        self.ctl("disable")
        self.assertEqual(tomllib.loads(self.path.read_text()), tomllib.loads(original))

    def test_startup_timeout_cleans_up_pid_and_enable_files(self):
        script = Path(self.argv[1])
        script.write_text(script.read_text().replace('"${attempts}" -lt 25', '"${attempts}" -lt 3'))
        router = script.parents[1] / "router/orchestrator_router.py"
        # The catalog loader imports this file successfully. Running it as the
        # router process exits before it opens the configured port.
        router.write_text(router.read_text().replace("sys.exit(main())", "sys.exit(1)"))
        result = self.ctl("enable", expected=1)
        self.assertIn("failed to become healthy", result.stderr)
        for path in [self.pid, self.path, self.home / "orchestrator_catalog.json",
                     self.home / "orchestrator-router.prev-state.json"]:
            self.assertFalse(path.exists(), path)

    def change_router_port(self):
        path = Path(self.argv[1]).parents[1] / "router/router_config.json"
        cfg = json.loads(path.read_text())
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            cfg["port"] = sock.getsockname()[1]
        path.write_text(json.dumps(cfg))
        return cfg["port"]

    def test_restart_rejects_changed_port_and_disable_allows_migration(self):
        self.path.write_text('model = "start"\n')
        self.ctl("enable")
        pid = self.pid.read_text()
        new_port = self.change_router_port()
        result = self.ctl("restart", expected=1)
        self.assertIn("disable", result.stderr)
        self.assertIn("enable", result.stderr)
        self.assertEqual(self.pid.read_text(), pid)
        self.ctl("disable")
        self.assertEqual(tomllib.loads(self.path.read_text()), {"model": "start"})
        self.ctl("enable")
        active = tomllib.loads(self.path.read_text())
        self.assertEqual(active["model_providers"]["orchestrator_local"]["base_url"],
                         f"http://127.0.0.1:{new_port}")

    def test_disable_keeps_manually_edited_provider_after_port_change(self):
        self.ctl("enable")
        self.change_router_port()
        self.path.write_text(self.path.read_text().replace("ChatGPT Plus)", "Renamed)"))
        self.ctl("disable")
        remaining = tomllib.loads(self.path.read_text())
        self.assertEqual(remaining["model_providers"]["orchestrator_local"]["name"],
                         "Orchestrator Local Router (Renamed)")

    def test_disable_legacy_created_provider_after_port_change(self):
        self.ctl("enable")
        self.change_router_port()
        state = self.home / "orchestrator-router.prev-state.json"
        state.write_text('{"created_provider": true}')
        self.ctl("disable")
        self.assertEqual(tomllib.loads(self.path.read_text()), {})

    def test_disable_without_orchestrator_preserves_audio_allowlist(self):
        original = 'model = "start"\nSKY_AUDIO_MODEL_ALLOWLIST = ["orchestrator", "other"]\n'
        self.path.write_text(original)
        self.ctl("disable")
        self.assertEqual(self.path.read_text(), original)

    def test_enable_disable_preserves_existing_user_hooks(self):
        hooks_file = self.home / "hooks.json"
        user_hook = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo user-hook"}]}
        hooks_file.write_text(json.dumps({"hooks": {"PreToolUse": [user_hook], "Stop": [{"matcher": "*", "hooks": [{"type": "command", "command": "true"}]}]}}))
        self.ctl("enable")
        merged = json.loads(hooks_file.read_text())
        self.assertEqual(len(merged["hooks"]["PreToolUse"]), 2)
        self.ctl("disable")
        restored = json.loads(hooks_file.read_text())
        self.assertEqual(restored["hooks"]["PreToolUse"], [user_hook])
        self.assertIn("Stop", restored["hooks"])

    def test_models_set_and_cache_stats_commands(self):
        self.ctl("enable")
        res_models = self.ctl("models")
        self.assertIn("Available models:", res_models.stdout)
        res_set = self.ctl("set", "--planner", "gpt-6.2-sol", "--planner-effort", "xhigh", "--executor", "gpt-6.2-sol", "--executor-effort", "low", "--review-interval", "12")
        self.assertIn("Updated live: gpt-6.2-sol (xhigh) -> gpt-6.2-sol (low)", res_set.stdout)
        res_stats = self.ctl("cache-stats")
        self.assertIn("Prompt Cache Hit Rate:", res_stats.stdout)

    def test_disable_restores_original_model_after_selecting_experiment_picker_entry(self):
        original = 'model = "start"\n'
        self.path.write_text(original)
        self.ctl("enable")
        exp_slug = "codex_experiment:orchestrator-pair--gpt-6.3-astra--gpt-6-luna"
        self.path.write_text(self.path.read_text().replace('model = "start"', f'model = "{exp_slug}"'))
        self.ctl("enable")
        self.ctl("disable")
        self.assertEqual(tomllib.loads(self.path.read_text()), tomllib.loads(original))
