#!/usr/bin/env python3
"""seatbelt.py: the macOS profile agy runs under in a snapshot. What the profile says is checked here on any machine;
test_seatbelt.sh runs it for real under sandbox-exec on a Mac."""
import os
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, f"{HERE}/../scripts")
import seatbelt  # noqa: E402


def prof(denied=(), home="/Users/x"):
    return seatbelt.profile("/snap", "/scratch", "/Users/x/.gemini-per2", "/skills/scripts", list(denied), home)


class Profile(unittest.TestCase):
    def test_writes_are_denied_everywhere_but_the_runs_own_places(self):
        p = prof()
        self.assertIn("(allow default)", p)
        self.assertIn("(deny file-write*)", p)
        allow = next(x for x in p.splitlines() if x.startswith("(allow file-write*"))
        for path in ("/snap", "/scratch", "/Users/x/.gemini-per2"):
            self.assertIn(f'(subpath "{path}")', allow)
        self.assertNotIn('"/Users/x")', allow)  # never the whole home

    def test_a_denied_path_is_unreadable_and_the_runs_own_dirs_are_allowed_back_after_it(self):
        lines = prof(["/Users/x/.ssh", "/Users/x/.gemini"]).splitlines()
        deny = lines.index('(deny file-read* (subpath "/Users/x/.ssh"))')
        back = next(i for i, x in enumerate(lines) if x.startswith("(allow file-read*"))
        self.assertGreater(back, deny)  # later rules win: the login dir, under a denied glob, is readable again
        self.assertIn('(subpath "/Users/x/.gemini-per2")', lines[back])
        self.assertIn('(deny file-read* (subpath "/Users/x/Library/Keychains"))', lines)

    def test_the_ways_out_of_an_open_box_are_closed(self):
        p = prof()
        self.assertIn("(deny appleevent-send)", p)
        self.assertIn('(global-name "com.apple.SecurityServer")', p)
        self.assertIn('(literal "/bin/launchctl")', p)
        self.assertNotIn('"/private/var/folders")', p.splitlines()[3])  # not the user's temp: only the cache dir

    def test_unix_sockets_under_home_and_temp_are_closed_except_the_scratch(self):
        lines = prof().splitlines()
        self.assertIn('(deny network-outbound (remote unix-socket (subpath "/Users/x")))', lines)
        self.assertIn('(deny network-outbound (remote unix-socket (subpath "/private/tmp")))', lines)
        last = max(i for i, x in enumerate(lines) if x.startswith("(deny network-outbound"))
        self.assertGreater(lines.index('(allow network-outbound (remote unix-socket (subpath "/scratch")))'), last)
        self.assertNotIn("(deny network-outbound)", lines)  # the network itself stays open

    def test_a_quote_or_backslash_in_a_path_cannot_end_the_string(self):
        p = prof(['/Users/x/a"b\\c'])
        self.assertIn('(subpath "/Users/x/a\\"b\\\\c")', p)

    def test_the_command_line_prints_it(self):
        out = subprocess.run([sys.executable, "-I", f"{HERE}/../scripts/seatbelt.py", "/snap", "/scratch", "/login", "/h", "/d"],
                             capture_output=True, text=True, check=True).stdout
        self.assertTrue(out.startswith("(version 1)\n"))
        self.assertIn('(subpath "/d")', out)
        self.assertEqual(subprocess.run([sys.executable, "-I", f"{HERE}/../scripts/seatbelt.py"],
                                        capture_output=True, text=True).returncode, 1)


if __name__ == "__main__":
    unittest.main()
