"""A native crash, which ends MINT with nothing in its log, writes the Python stack of each thread to
mint_crash_<computer>.log, in the folder of the logs."""

import os
import platform
import subprocess
import sys
import tempfile
import unittest

# What MINT does at its start, then a segmentation fault.
CRASH = ("import faulthandler; from mint.__main__ import keep_native_crashes; keep_native_crashes(); "
         "faulthandler._sigsegv()")


class NativeCrashTest(unittest.TestCase):

    def test_a_native_crash_writes_the_stack_of_each_thread_in_the_folder_of_the_logs(self):
        with tempfile.TemporaryDirectory() as folder:
            crashed = subprocess.run([sys.executable, '-c', CRASH], env=dict(os.environ, IPLOT_LOG_PATH=folder),
                                     capture_output=True, timeout=300)
            with open(os.path.join(folder, 'logs', f"mint_crash_{platform.node()}.log"), encoding='utf-8') as f:
                written = f.read()

        self.assertNotEqual(crashed.returncode, 0)
        self.assertIn("(most recent call first)", written)
        self.assertIn('File "<string>", line 1', written)


if __name__ == '__main__':
    unittest.main()
