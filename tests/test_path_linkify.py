"""Regression tests for the path-link helpers in static/chat/render.js (runs the real functions under Node)."""
import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

CHAT_JS = Path(__file__).resolve().parent.parent / "static" / "chat" / "render.js"
RUNNER = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[1], 'utf8');
const names = ['pathSpaceSource', 'windowsPathSource', 'unixPathSource', 'drivePathProtectSource',
  'uncPathSource', 'protectedPathSource'];
const code = src.match(/const PATH_WORD[^\r\n]*/)[0] + '\n' + src.match(/const PATH_END[^\r\n]*/)[0] + '\n' + src.match(/const PATH_MORE[^\r\n]*/)[0] + '\n' + names.map((n) => src.match(new RegExp('function ' + n + '[\\s\\S]*?\\r?\\n}\\r?\\n'))[0]).join('\n');
const api = new Function(code + ';return {windowsPathSource, unixPathSource, protectedPathSource, PATH_END, PATH_MORE};')();
const cases = JSON.parse(fs.readFileSync(0, 'utf8'));
console.log(JSON.stringify(cases.map(([platform, text, mode]) => {

  if (mode === 'protect') return text.match(new RegExp(api.protectedPathSource(), 'g')) || [];
  const windowsPaths = [...text.matchAll(new RegExp(String.raw`(?<![=\/])` + api.windowsPathSource() + api.PATH_END + api.PATH_MORE, 'g'))];
  const unixPaths = platform === 'win32' ? [] :
    [...text.matchAll(new RegExp(String.raw`(?<![=\w])` + api.unixPathSource() + api.PATH_END + api.PATH_MORE, 'g'))].filter(unix =>
      !windowsPaths.some(win => unix.index >= win.index && unix.index < win.index + win[0].length));
  return [...windowsPaths, ...unixPaths].sort((a, b) => a.index - b.index).map(match => match[0]);
})));
"""


def run(cases):
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    done = subprocess.run(["node", "-e", RUNNER, str(CHAT_JS)], input=json.dumps(cases), capture_output=True,
                          text=True, timeout=30, creationflags=flags)
    if done.returncode:
        raise AssertionError(done.stderr)
    return json.loads(done.stdout)


@unittest.skipUnless(shutil.which("node"), "node is required")
class LinkifyPathsTests(unittest.TestCase):
    def check(self, platform, text, expected):
        self.assertEqual(run([[platform, text]])[0], expected, text)

    def test_trailing_prose_is_not_linked(self):
        self.check("win32", r"in C:\Users\DL\Documents\Github 2. start the localhost dashboard 3. open browser",
                   [r"C:\Users\DL\Documents\Github"])
        self.check("linux", "open /Users/DL/Github 2. start the x", ["/Users/DL/Github"])

    def test_names_with_spaces_stay_whole(self):
        self.check("win32", r"open C:\Program Files and then", [r"C:\Program Files"])
        self.check("win32", r"open C:\Program Files\app.exe now", [r"C:\Program Files\app.exe"])
        self.check("win32", r"open C:\Users\DL\My Notes.txt please", [r"C:\Users\DL\My Notes.txt"])
        self.check("win32", r"open C:\Users\DL\my notes.txt please", [r"C:\Users\DL\my notes.txt"])
        self.check("win32", r"see C:\Users\My Docs\Github\x.txt now", [r"C:\Users\My Docs\Github\x.txt"])
        self.check("linux", "open /Users/My Docs/Github/a.txt now", ["/Users/My Docs/Github/a.txt"])

    def test_two_paths_on_one_line_stay_separate(self):
        self.check("win32", r"C:\a\b then read C:\x\y", [r"C:\a\b", r"C:\x\y"])
        self.check("linux", "/home/user/file then read /tmp/other", ["/home/user/file", "/tmp/other"])
        self.check("linux", "C:/Users/DL/x and /tmp/y", ["C:/Users/DL/x", "/tmp/y"])

    def test_sentence_punctuation_is_not_part_of_the_path(self):
        self.check("win32", r"saved to C:\Users\DL\out.txt.", [r"C:\Users\DL\out.txt"])
        self.check("linux", "look in /tmp/build.", ["/tmp/build"])

    def test_markdown_path_protection_uses_the_same_boundaries(self):
        # renderMarkdown protects these spans from escape handling; prose must stay outside them.
        self.assertEqual(run([["win32", r"in C:\Users\DL\Github 2. start the \new thing", "protect"]])[0],
                         [r"C:\Users\DL\Github"])
        self.assertEqual(run([["win32", r"open C:\Program Files and C:\x\y", "protect"]])[0],
                         [r"C:\Program Files and C:\x\y"])  # protection may span two close paths; linking does not

    def test_lowercase_windows_drive(self):
        path = r"c:\temp\ai-usage-data\{AI-provider}.json"
        self.assertEqual(run([["win32", path, "protect"]])[0], [path])
        self.check("win32", r"c:\temp d:\new\tests", [r"c:\temp", r"d:\new\tests"])

    def test_unc_text_is_protected_from_escape_handling(self):
        self.assertEqual(run([["win32", r"\\server\new\tests", "protect"]])[0], [r"\\server\new\tests"])
        self.assertEqual(run([["win32", r"open \\files\team share\x", "protect"]])[0], [r"\\files\team share\x"])


if __name__ == "__main__":
    unittest.main()
