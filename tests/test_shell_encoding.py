"""Regression tests for multi-byte output from a persistent shell."""

import asyncio
import os
import sys
import unittest

from trae_agent.tools.bash_tool import _BashSession
from trae_agent.tools.run import decode_shell_output, run


def emit(stdout=b"", stderr=b"", status=0):
    """Use ASCII command text and emit exact bytes, independent of PYTHONUTF8."""
    return (
        f'"{sys.executable}" -c "import sys;'
        f"sys.stdout.buffer.write(bytes.fromhex('{stdout.hex()}'));"
        f"sys.stderr.buffer.write(bytes.fromhex('{stderr.hex()}'));"
        f'sys.exit({status})"'
    )


class ShellEncoding(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = _BashSession()
        self.session._timeout = 10
        await self.session.start()
        self.addAsyncCleanup(self.session.stop)

    async def test_utf8_both_streams_after_invalid_output(self):
        invalid = await self.session.run(emit(b"\xff\xfe", b"\x81"))
        self.assertEqual(invalid.error_code, 0)
        result = await self.session.run(emit("中文🙂".encode(), "错误".encode()))
        self.assertEqual((result.output, result.error, result.error_code), ("中文🙂", "错误", 0))

    async def test_split_character_and_split_marker(self):
        stream = asyncio.StreamReader(limit=12)
        task = asyncio.create_task(self.session._read_frame(stream, b"END"))
        stream.feed_data(b"123456789012345\xe4")
        await asyncio.sleep(0)
        stream.feed_data(b"\xb8\xadEN")
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        stream.feed_data(b"D")
        self.assertEqual(decode_shell_output(await asyncio.wait_for(task, 1)), "123456789012345中")

    async def test_large_output_both_streams(self):
        cmd = (
            f'"{sys.executable}" -c "import sys;'
            "sys.stdout.buffer.write(b'a'*220000);"
            "sys.stderr.buffer.write(b'b'*220000)\""
        )
        result = await self.session.run(cmd)
        self.assertEqual(len(result.output), 220000)
        self.assertEqual(len(result.error), 220000)
        self.assertEqual(result.error_code, 0)

    async def test_failure_status_then_clean_command(self):
        failed = await self.session.run(emit(stderr="失败".encode(), status=7))
        self.assertEqual((failed.output, failed.error, failed.error_code), ("", "失败", 7))
        clean = await self.session.run("echo hello")
        self.assertEqual((clean.output, clean.error, clean.error_code), ("hello", "", 0))

    @unittest.skipUnless(os.name == "nt", "Windows CMD only")
    async def test_windows_native_code_page_and_utf8(self):
        try:
            native = "版本 中文".encode("oem")
        except UnicodeEncodeError:
            self.skipTest("The system OEM code page cannot represent Chinese")
        mixed = native + b"\r\n" + "另一行🙂".encode()
        result = await self.session.run(emit(mixed, native))
        self.assertEqual(result.output, "版本 中文\r\n另一行🙂")
        self.assertEqual(result.error, "版本 中文")
        self.assertEqual(await run(emit(native, native)), (0, "版本 中文", "版本 中文"))
        await self.session.run("set CODER_ENCODING_TEST=中文")
        self.assertEqual((await self.session.run("echo !CODER_ENCODING_TEST!")).output, "中文")
