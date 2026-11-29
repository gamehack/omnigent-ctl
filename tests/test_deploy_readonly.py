"""Exercise release promotion and rollback with local synthetic entry points."""
import importlib.util
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

spec = importlib.util.spec_from_file_location(
    "deploy_readonly", Path(__file__).parents[1] / "scripts/deploy_readonly.py"
)
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)


class DeploymentTest(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(TemporaryDirectory())
        base = Path(self.temp)
        self.root = base / "deploy"
        self.root.mkdir()
        self.launcher = base / "omnigent-ctl"
        self.skill = base / "SKILL.md"
        self.endpoints = ((self.launcher, deploy.ENTRY), (self.skill, deploy.SKILL))
        self.release = self.root / "candidate"
        (self.release / "bin").mkdir(parents=True)
        (self.release / deploy.ENTRY).write_text("candidate launcher")
        (self.release / deploy.SKILL).write_text("candidate skill")

    def test_preserve_legacy_then_switch_and_rollback_both(self):
        self.launcher.write_text("legacy launcher")
        self.skill.write_text("legacy skill")
        deploy.promote(self.root, self.endpoints, self.release)
        self.assertEqual(self.launcher.read_text(), "candidate launcher")
        self.assertEqual(self.skill.read_text(), "candidate skill")
        cli_link, skill_link = self.launcher.readlink(), self.skill.readlink()
        deploy.rollback(self.root)
        self.assertEqual(self.launcher.read_text(), "legacy launcher")
        self.assertEqual(self.skill.read_text(), "legacy skill")
        self.assertEqual((self.launcher.readlink(), self.skill.readlink()), (cli_link, skill_link))

    def test_partial_legacy_is_preserved(self):
        self.launcher.write_text("legacy launcher")
        with self.assertRaises(deploy.DeploymentError):
            deploy.promote(self.root, self.endpoints, self.release)
        self.assertEqual(self.launcher.read_text(), "legacy launcher")
        self.assertFalse(self.skill.is_symlink())

    def test_first_install_switches_existing_entry_points(self):
        deploy.promote(self.root, self.endpoints, self.release)
        self.assertEqual(self.launcher.read_text(), "candidate launcher")
        self.assertEqual(self.skill.read_text(), "candidate skill")
        with self.assertRaises(deploy.DeploymentError):
            deploy.rollback(self.root)
