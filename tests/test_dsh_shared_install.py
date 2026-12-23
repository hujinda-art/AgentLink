from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from tree_node_dsh.install_desktop import install


class SharedInstaller(unittest.TestCase):
    def test_profile_upgrade_preserves_neighbors_and_reinstall(self):
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            profile = home / "profiles/desktop/cordis.patch.yml"
            profile.parent.mkdir(parents=True)
            before = "- insert:\n  - id: existing\n    name: first\n"
            after = "  - id: sibling\n    name: last\n"
            old = "  - id: tree-desktop-node\n    name: \n      file:///old.mjs\n    config:\n      stateDirectory: old\n"
            profile.write_text(before + old + after, encoding="utf8")
            args = (Path(__file__).resolve().parents[1], home, home / "release")
            services = install(*args, 8765, 18765)
            self.assertEqual([x["id"] for x in services], ["dev", "release"])
            self.assertFalse((home / "release").exists())
            output = profile.read_text(encoding="utf8")
            self.assertTrue(output.startswith(before) and output.endswith(after))
            self.assertEqual(output.count("id: tree-desktop-node"), 1)
            self.assertNotIn("old.mjs", output)
            self.assertNotIn("token", output)
            self.assertEqual((home / "tree-shared/previous-tree-entry.yml").read_text(encoding="utf8"), old)
            install(*args, 8765, 18765)
            with self.assertRaises(ValueError):
                install(*args, 8765, 8765)
            self.assertEqual(output, profile.read_text(encoding="utf8"))
