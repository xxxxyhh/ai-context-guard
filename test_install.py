"""Context Check 一键安装与卸载单元测试（仅在临时目录运行，不改动真实用户目录）。"""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

import install


class TestOneClickInstaller(unittest.TestCase):
    def test_install_and_uninstall_antigravity_plugin(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_home = Path(tmpdir) / "home"
            fake_ws = Path(tmpdir) / "project"
            fake_home.mkdir()
            fake_ws.mkdir()

            plugin_dir = install.install_antigravity_plugin(fake_ws, home_dir=fake_home)
            self.assertTrue((plugin_dir / "plugin.json").exists())
            self.assertTrue((plugin_dir / "hooks.json").exists())
            self.assertTrue((plugin_dir / "README.md").exists())

            pj = json.loads((plugin_dir / "plugin.json").read_text(encoding="utf-8"))
            self.assertEqual(pj["name"], "context-check")
            hj = json.loads((plugin_dir / "hooks.json").read_text(encoding="utf-8"))
            self.assertIn("context-check", hj)
            self.assertIn(str(fake_ws.resolve()), hj["context-check"]["PreInvocation"][0]["command"])

            self.assertTrue(install.uninstall_antigravity_plugin(home_dir=fake_home))
            self.assertFalse(plugin_dir.exists())
            self.assertFalse(install.uninstall_antigravity_plugin(home_dir=fake_home))

    def test_dsh_registry_package_prevents_double_install(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            profile = Path(home) / ".dsh/profiles/desktop"
            profile.mkdir(parents=True)
            manifest = profile / "package.json"
            original = json.dumps({"dependencies": {"dsh-ai-context-guard": "0.2.0"}})
            manifest.write_text(original, encoding="utf-8")
            self.assertFalse(install.install_dsh_desktop_plugin(Path(home))[0])
            self.assertFalse(install.uninstall_dsh_desktop_plugin(Path(home))[0])
            self.assertEqual(manifest.read_text(encoding="utf-8"), original)
            self.assertFalse((profile / "node_modules").exists())

    def test_install_and_uninstall_dsh_desktop_plugin(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_home = Path(tmpdir) / "home"
            desktop_dir = fake_home / ".dsh" / "profiles" / "desktop"
            desktop_dir.mkdir(parents=True)
            pkg_path = desktop_dir / "package.json"
            pkg_path.write_text(
                json.dumps(
                    {
                        "name": "dsh-profile-desktop",
                        "dependencies": {"existing-plugin": "1.0.0"},
                        "dsh": {"profile": {"bundles": ["existing-plugin"]}},
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

            ok, _ = install.install_dsh_desktop_plugin(home_dir=fake_home)
            self.assertTrue(ok)
            self.assertTrue((desktop_dir / "package.json.bak").exists())
            self.assertTrue((desktop_dir / "node_modules" / "context-check-dsh").is_symlink())

            pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
            self.assertIn("context-check-dsh", pkg["dependencies"])
            self.assertIn("context-check-dsh", pkg["dsh"]["profile"]["bundles"])
            self.assertIn("existing-plugin", pkg["dependencies"])

            ok_un, _ = install.uninstall_dsh_desktop_plugin(home_dir=fake_home)
            self.assertTrue(ok_un)
            self.assertFalse((desktop_dir / "node_modules" / "context-check-dsh").exists())
            pkg_after = json.loads(pkg_path.read_text(encoding="utf-8"))
            self.assertNotIn("context-check-dsh", pkg_after["dependencies"])
            self.assertNotIn("context-check-dsh", pkg_after["dsh"]["profile"]["bundles"])
            # 确认不影响用户原有其他插件
            self.assertIn("existing-plugin", pkg_after["dependencies"])
            self.assertIn("existing-plugin", pkg_after["dsh"]["profile"]["bundles"])


if __name__ == "__main__":
    unittest.main()
