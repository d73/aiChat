import ast
import posixpath
import re
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

from tools import build_release


def relative_link_targets(markdown: str) -> set[str]:
    markdown_links = re.findall(
        r"""\[[^\]\n]*\]\(\s*(?:<([^>\n]+)>|((?:[^()\s]|\([^()\s]*\))+))"""
        r"""(?:\s+(?:"[^"]*"|'[^']*'))?\s*\)""",
        markdown,
    )
    html_images = re.findall(r"""<img\b[^>]*?\s+src\s*=\s*(['"])(.*?)\1""", markdown, re.IGNORECASE)
    destinations = [bracketed or bare for bracketed, bare in markdown_links]
    destinations.extend(source for _, source in html_images)
    paths = set()
    for destination in destinations:
        url = urlsplit(destination)
        if url.scheme or url.netloc or not url.path or url.path.startswith("/"):
            continue
        paths.add(posixpath.normpath(unquote(url.path)))
    return paths


class BuildReleaseTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(build_release, "ROOT", self.root))
        self.enterContext(patch.object(build_release, "DISTRIBUTION", ("aichat/VERSION", "static/index.html")))
        (self.root / "aichat").mkdir()
        (self.root / "aichat/VERSION").write_text("1.2.3\n", encoding="utf-8")
        (self.root / "static").mkdir()
        (self.root / "static/index.html").write_text("<main>Chat</main>", encoding="utf-8")

    def test_build_packages_only_manifest_files_under_release_directory(self):
        for name in ("config.local.toml", "data/history.jsonl", "static/local.js", "static/cache.log"):
            extra = self.root / name
            extra.parent.mkdir(parents=True, exist_ok=True)
            extra.touch()

        output = self.root / "dist" / "aiChat-1.2.3.zip"
        self.assertEqual(Path(build_release.build()), output)
        with zipfile.ZipFile(output) as archive:
            self.assertEqual(
                {item.filename for item in archive.infolist() if not item.is_dir()},
                {"aiChat-1.2.3/aichat/VERSION", "aiChat-1.2.3/static/index.html"},
            )
            self.assertEqual(archive.read("aiChat-1.2.3/static/index.html"), b"<main>Chat</main>")
        self.assertEqual(list((self.root / "logs").glob(".release-*")), [])

    def test_missing_file_names_the_entry_and_keeps_previous_archive(self):
        output = self.root / "dist" / "aiChat-1.2.3.zip"
        output.parent.mkdir(exist_ok=True)
        output.write_bytes(b"previous archive")
        (self.root / "static/index.html").unlink()

        with self.assertRaisesRegex(FileNotFoundError, "static/index.html"):
            build_release.build()
        self.assertEqual(output.read_bytes(), b"previous archive")
        self.assertEqual(list((self.root / "logs").glob(".release-*")), [])


class DistributionTests(unittest.TestCase):
    def test_readme_link_targets_are_packaged(self):
        readme = (build_release.ROOT / "README.md").read_text(encoding="utf-8")
        missing = relative_link_targets(readme).difference(build_release.DISTRIBUTION)
        self.assertFalse(missing, f"README targets missing from release: {', '.join(sorted(missing))}")

    def test_root_entry_points(self):
        self.assertFalse(list(build_release.ROOT.glob("*.py")))
        for name in ("start.bat", "stop.bat", "restart.bat", "scripts/run.py",
                     "scripts/wrapper.py", "scripts/wrapper_api.py"):
            self.assertIn(name, build_release.DISTRIBUTION)
            self.assertTrue((build_release.ROOT / name).is_file())

    def test_standalone_loop_guard_modules_are_release_entries(self):
        modules = {
            "aichat/common/atomic_io.py",
            "aichat/common/loop_guard_state.py",
            "aichat/server/loop_trip_journal.py",
        }
        self.assertFalse(modules.difference(build_release.DISTRIBUTION))

    def test_packaged_python_modules_include_local_absolute_imports(self):
        distribution = set(build_release.DISTRIBUTION)
        root = build_release.ROOT
        for source in sorted(distribution):
            if not source.endswith(".py"):
                continue
            tree = ast.parse((root / source).read_text(encoding="utf-8"), filename=source)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    modules = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    package = source.removesuffix(".py").split("/")[:-1]
                    if node.level:
                        package = package[:len(package) - node.level + 1]
                    base = ".".join([*package, node.module] if node.level and node.module
                                    else package if node.level else [node.module])
                    modules = [base, *(f"{base}.{alias.name}" for alias in node.names)]
                else:
                    continue
                for module in modules:
                    stem = module.replace(".", "/")
                    for target in (f"{stem}.py", f"{stem}/__init__.py"):
                        if (root / target).is_file():
                            self.assertTrue(
                                target in distribution,
                                f"{source}:{node.lineno} imports {module}, missing release entry {target}",
                            )


if __name__ == "__main__":
    unittest.main()
