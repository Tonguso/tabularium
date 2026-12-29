"""The process that owns the agents runs at normal priority, however it was launched.

Windows Task Scheduler starts a task as background work: below-normal CPU, low disk priority, memory priority 2 of 5.
Everything the supervisor starts inherits that, so on a busy machine the agents' memory was taken back first and
fetched last (2026-12-29)."""
import subprocess
import sys
import unittest
from unittest import mock

from tabularium import cli
from tabularium.core import execution_host

BACKGROUND_THEN_NORMAL = r"""
import ctypes
from tabularium.core import execution_host
k32, ntdll = ctypes.WinDLL("kernel32"), ctypes.WinDLL("ntdll")
k32.GetCurrentProcess.restype = ctypes.c_void_p
k32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
k32.GetPriorityClass.argtypes = [ctypes.c_void_p]
ntdll.NtSetInformationProcess.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
ntdll.NtQueryInformationProcess.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p]
me = k32.GetCurrentProcess()
def read():
    out = [k32.GetPriorityClass(me)]
    for info_class in (33, 39):
        value = ctypes.c_uint32(99)
        ntdll.NtQueryInformationProcess(me, info_class, ctypes.byref(value), 4, None)
        out.append(value.value)
    return out
k32.SetPriorityClass(me, 0x4000)                    # as Task Scheduler starts a task: below normal,
for info_class, value in ((33, 1), (39, 2)):        # low disk priority, memory priority 2
    setting = ctypes.c_uint32(value)
    ntdll.NtSetInformationProcess(me, info_class, ctypes.byref(setting), 4)
before = read()
execution_host.normal_priority()
print(before, read())
"""


class SupervisorPriority(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows priorities")
    def test_a_process_started_as_background_work_becomes_normal(self):
        done = subprocess.run([sys.executable, "-c", BACKGROUND_THEN_NORMAL], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.stdout.strip(), "[16384, 1, 2] [32, 2, 5]", done.stderr)

    def test_the_supervisor_sets_its_priority_before_it_starts_anything(self):
        order = []
        with mock.patch.object(execution_host, "normal_priority", lambda: order.append("priority")), \
                mock.patch.object(cli, "supervisor_on_the_release", lambda home: order.append("start") or 0):
            with self.assertRaises(SystemExit):
                cli.main(["supervisor"])
        self.assertEqual(order, ["priority", "start"])


if __name__ == "__main__":
    unittest.main()
