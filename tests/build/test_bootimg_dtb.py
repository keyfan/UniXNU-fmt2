#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""The boot image uses the device tree the payload step compiled."""
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
from unixnu import cli
from unixnu.util import Error


class BootimgDtbTests(unittest.TestCase):
    """board.toml names no [bootimg] dtb, so the one the payload compiled is the one to use."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='bootimg-dtb-test-')
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name)
        self.tree = self.work / 'tree'
        self.tree.mkdir()
        self.ctx = SimpleNamespace(work=self.work, tree=self.tree, board={'bootimg': {}, 'payload': {}},
                                   args=SimpleNamespace(fd=None, ramdisk=None, output=None, target=None, dtb=None),
                                   refuse_example=lambda: None)
        self.ctx.option = lambda key, env: None
        self.payload_image = self.work / 'payload.img'

    def bootimg(self):
        with patch.object(cli, 'need_uefi', return_value=Path('uefi')), \
             patch.object(cli.firmware, 'fd_path', return_value=Path('uefi.fd')), \
             patch.object(cli.payload, 'paths', return_value=(self.work, self.payload_image, None)), \
             patch.object(cli.bootimg, 'build') as build:
            cli.cmd_bootimg(self.ctx)
            build.assert_called_once()
            return build.call_args.args

    def test_compiled_device_tree_fills_the_gap(self):
        compiled = self.work / 'device-tree' / 'hardware.dtb'
        compiled.parent.mkdir()
        compiled.write_bytes(b'dtb')
        args = self.bootimg()
        self.assertEqual(args[3], compiled)
        self.assertIsNone(args[4])

    def test_explicit_dtb_still_wins(self):
        compiled = self.work / 'device-tree' / 'hardware.dtb'
        compiled.parent.mkdir()
        compiled.write_bytes(b'dtb')
        self.ctx.option = lambda key, env: Path('explicit.dtb') if key == 'dtb' else None
        args = self.bootimg()
        self.assertEqual(args[3], Path('explicit.dtb'))

    def test_no_device_tree_anywhere_is_still_absent(self):
        # bootimg.build() is the one that refuses a missing tree; the fallback
        # must not invent a path when the payload step never ran.
        args = self.bootimg()
        self.assertIsNone(args[3])


if __name__ == '__main__':
    unittest.main()
