#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""The shim's ARM64 header is checked against the volume it actually copies.

The pinned Mu-Silicium BootShim.S writes ``.quad FD_SIZE`` into ``image_size``
and its copy loop moves exactly ``FD_SIZE`` bytes, so the header describes the
firmware volume alone.  A later BootShim computes ``FD_SIZE + (_Payload - _Head)``
instead.  The first version of this check demanded only the second spelling and
therefore refused every image the pinned revision can produce -- which is why the
image job could never go green.  Both spellings pass; anything else is reported.
"""
from pathlib import Path
import struct
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
from unixnu.bootimg import shim_header_mismatch

BASE = 0x9fc00000
SIZE = 0x300000


def shim(text=BASE, image=SIZE, magic=b'ARM\x64', length=112):
    """A shim image: 8 bytes of instructions, the two header words, padding."""
    head = bytearray(length)
    struct.pack_into('<QQ', head, 8, text, image)
    head[56:60] = magic
    return bytes(head)


class ShimHeaderTests(unittest.TestCase):

    def test_the_pinned_revision_names_the_volume_alone(self):
        self.assertIsNone(shim_header_mismatch(shim(), BASE, SIZE, True))

    def test_a_later_revision_names_the_volume_plus_the_shim(self):
        self.assertIsNone(shim_header_mismatch(shim(image=SIZE + 112), BASE, SIZE, True))

    def test_the_base_is_the_firmware_volume(self):
        problem = shim_header_mismatch(shim(text=0x80000000), BASE, SIZE, True)
        self.assertIn('0x80000000', problem)
        self.assertIn(f'{BASE:#x}', problem)

    def test_a_size_that_is_neither_spelling_is_reported(self):
        problem = shim_header_mismatch(shim(image=SIZE * 2), BASE, SIZE, True)
        self.assertIn(f'{SIZE * 2:#x}', problem)
        self.assertIn(f'{SIZE:#x}', problem)

    def test_a_shim_without_the_magic_is_reported(self):
        self.assertIn('ARM64 magic', shim_header_mismatch(shim(magic=b'\0\0\0\0'), BASE, SIZE, True))

    def test_a_header_nobody_asked_for_is_not_checked(self):
        # REQUIRES_KERNEL_HEADER=0 builds a shim with no header at all.
        self.assertIsNone(shim_header_mismatch(b'\0' * 64, BASE, SIZE, False))


if __name__ == '__main__':
    unittest.main()
