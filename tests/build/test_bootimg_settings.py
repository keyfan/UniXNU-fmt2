#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""The board's load addresses reach the boot image header.

board.toml spells the load addresses in ``[bootimg]`` (``pagesize``,
``kernel_offset``, ``ramdisk_offset``, ``tags_offset``) and the rest of the
header in ``[bootimg.image]`` (``header_version``, ``base``).  ``settings()``
read only the second table, so a board that said ``tags_offset = 0x100`` still
got the default ``0x1e00000`` and the image job failed at the step that reads
the produced header back -- after the build step had reported success.
"""
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
from unixnu.bootimg import DEFAULTS, settings


class BootimgSettingsTests(unittest.TestCase):

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='bootimg-settings-test-')
        self.addCleanup(self.temp.cleanup)
        self.uefi = Path(self.temp.name)
        (self.uefi / 'Resources' / 'Configs').mkdir(parents=True)
        self.write_config('''
[uefi_fd]
base = 0x9fc00000
size = 0x300000

[boot_shim]
requires_kernel_header = true

[boot_image]
header_version = 0
tags_offset = 0x1e00000
''')

    def write_config(self, text):
        (self.uefi / 'Resources' / 'Configs' / 'enchilada.toml').write_text(text, encoding='utf-8')

    def settings(self, board):
        ctx = SimpleNamespace(board=board)
        return settings(ctx, self.uefi)

    def test_the_board_offsets_win_over_the_defaults(self):
        values, base, size, requires_header, _config = self.settings({
            'firmware': {'config': 'enchilada'},
            'bootimg': {'pagesize': 4096, 'kernel_offset': 0x8000,
                        'ramdisk_offset': 0x1000000, 'tags_offset': 0x100,
                        'image': {'header_version': 1, 'base': 0}},
        })
        self.assertEqual(values['tags_offset'], 0x100)
        self.assertEqual(values['ramdisk_offset'], 0x1000000)
        self.assertEqual(values['header_version'], 1)
        self.assertEqual(base, 0x9fc00000)
        self.assertEqual(size, 0x300000)
        self.assertTrue(requires_header)

    def test_the_image_table_is_the_more_specific_one(self):
        # Both tables can name a key; the one inside [bootimg.image] is the
        # deliberate override and must not be shadowed by the scalar above it.
        values, *_ = self.settings({
            'firmware': {'config': 'enchilada'},
            'bootimg': {'tags_offset': 0x100, 'image': {'tags_offset': 0x200}},
        })
        self.assertEqual(values['tags_offset'], 0x200)

    def test_a_board_that_names_nothing_keeps_the_defaults(self):
        values, *_ = self.settings({'firmware': {'config': 'enchilada'}, 'bootimg': {}})
        self.assertEqual(values['tags_offset'], DEFAULTS['tags_offset'])

    def test_the_config_still_supplies_what_the_board_omits(self):
        values, *_ = self.settings({'firmware': {'config': 'enchilada'}, 'bootimg': {'pagesize': 2048}})
        self.assertEqual(values['pagesize'], 2048)
        self.assertEqual(values['tags_offset'], 0x1e00000)

    def test_a_board_key_that_is_not_a_flag_is_ignored(self):
        # [bootimg] carries non-mkbootimg keys too (dtb_node, template,
        # max_image_bytes); they must not leak into the command line.
        values, *_ = self.settings({
            'firmware': {'config': 'enchilada'},
            'bootimg': {'pagesize': 4096, 'dtb_node': [{'path': '/chosen'}], 'max_image_bytes': 4096},
        })
        self.assertNotIn('dtb_node', values)
        self.assertNotIn('max_image_bytes', values)


if __name__ == '__main__':
    unittest.main()
