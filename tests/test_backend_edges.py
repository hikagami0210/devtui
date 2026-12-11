import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from devtui.backend import Mise
from devtui.__main__ import config_path
from devtui.config import Config, UserError, load
from devtui.git import current_branch


class BackendInputTests(unittest.TestCase):
    def setUp(self):
        config = Config(Path.cwd() / "mise.toml", (), ("api",))
        with patch.dict("os.environ", {}, clear=True):
            self.backend = Mise(config, sys.executable)

    def test_invalid_names_raise_a_user_error_instead_of_crashing_poll(self):
        for query in (self.backend.servers, self.backend.tasks):
            for name in (None, 17, [], ""):
                with self.subTest(query=query.__name__, name=name), \
                        patch.object(self.backend, "read", return_value=json.dumps([{"name": name}])):
                    with self.assertRaisesRegex(UserError, "JSON"):
                        query()

    def test_invalid_server_status_is_reported_before_rows_are_rendered(self):
        entry = {"name": "api", "root": str(self.backend.config.root), "status": None}
        with patch.object(self.backend, "read", return_value=json.dumps([entry])):
            with self.assertRaisesRegex(UserError, "status"):
                self.backend.servers()

    def test_repo_path_with_unknown_user_produces_config_error(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "mise.toml"
            config.write_text('[_.devtui.repos.example]\npath="~nonexistent_devtui_test_fixture/src"\n')
            with self.assertRaisesRegex(UserError, "repo example"):
                load(config)

    def test_explicit_unknown_user_path_produces_a_user_error(self):
        path = Path("~nonexistent_devtui_test_fixture/mise.toml")
        for arguments in ({"workspace": path}, {"explicit": path}):
            with self.subTest(arguments=arguments), self.assertRaises(UserError):
                config_path(**arguments)


class GitBranchEdges(unittest.TestCase):
    def test_same_named_tag_does_not_change_branch_name_in_checkout_or_subdirectory(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)

            def git(*args):
                subprocess.run(["git", *args], cwd=repo, capture_output=True, check=True)

            git("init", "-b", "topic")
            git("-c", "user.name=DevTUI Test", "-c", "user.email=test@example.invalid",
                "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
                "commit", "--allow-empty", "-m", "fixture")
            git("tag", "topic")
            nested = repo / "subdir"
            nested.mkdir()
            self.assertEqual(current_branch(repo), "topic")
            self.assertEqual(current_branch(nested), "topic")

    def test_non_repo_does_not_spawn_another_git_command(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch("devtui.git.subprocess.run", wraps=subprocess.run) as run:
            self.assertEqual(current_branch(Path(directory)), "-")
            run.assert_called_once()
