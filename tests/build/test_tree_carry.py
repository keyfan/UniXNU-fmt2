#!/usr/bin/env python3
"""The assembled tree has to carry the board data a copied script reads.

`unixnu tree` copies the device repository's scripts into the tree, and a copied script
resolves its own root to the tree.  So a directory the recipe reads has to be linked into
the tree, or the build dies with FileNotFoundError long after every check has passed --
which is exactly what `tree/firmware/a630_gmu.bin` did on the first kernel run that got
as far as the board archive.
"""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
from unixnu import tree as tree_module


def build_device(root):
    """A device repository with one of each kind of directory the rule has to sort."""
    device = root / 'device'
    for name in ('drivers', 'kits', 'patches', 'refer', 'package', 'scripts'):
        (device / name).mkdir(parents=True)
    (device / 'package' / 'Board.c').write_text('int board;\n', encoding='utf-8')
    (device / 'scripts' / 'gen-firmware.py').write_text(
        "ROOT = None\nBLOB = ROOT / 'firmware' / 'a630_gmu.bin'\n", encoding='utf-8')
    (device / 'firmware').mkdir()
    (device / 'firmware' / 'a630_gmu.bin').write_bytes(b'\x00\x04\x3f\x80' * 4)
    (device / 'dts').mkdir()
    (device / 'dts' / 'board.dts').write_text('/dts-v1/;\n', encoding='utf-8')
    (device / 'build').mkdir()
    (device / 'build' / 'stale.o').write_bytes(b'stale')
    (device / '.cache' / 'firmware').mkdir(parents=True)
    (device / '.git').mkdir()
    return device


def build_context(root, device):
    tree = root / 'tree'
    return SimpleNamespace(
        root=ROOT,
        device=device,
        tree=tree,
        name='enchilada',
        soc=None,
        board={'board': {'name': 'enchilada', 'kit': 'enchilada'}},
    )


def modules_for(device):
    return {
        ('package', 'main'): SimpleNamespace(path=device / 'package', kind='package'),
        ('patch', 'device'): SimpleNamespace(path=device / 'patches', kind='patch'),
    }


class TreeCarryTests(unittest.TestCase):
    def assemble(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__('shutil').rmtree(root, ignore_errors=True))
        device = build_device(root)
        ctx = build_context(root, device)
        tree_module.assemble(ctx, modules_for(device))
        return ctx

    def test_board_data_is_carried(self):
        ctx = self.assemble()
        self.assertTrue((ctx.tree / 'firmware' / 'a630_gmu.bin').is_file(),
                        'firmware/ is board data a copied recipe reads; the tree must carry it')
        self.assertTrue((ctx.tree / 'dts' / 'board.dts').is_file(),
                        'dts/ is board data; the tree must carry it')

    def test_tree_owned_directories_are_not_links_to_the_device(self):
        ctx = self.assemble()
        build = ctx.tree / 'build'
        self.assertTrue(build.is_dir())
        self.assertFalse((build / 'stale.o').exists(),
                         'build/ belongs to the tree; a device build directory must not leak in')
        scripts = ctx.tree / 'scripts'
        self.assertTrue((scripts / 'gen-firmware.py').is_file())
        self.assertFalse(scripts.is_symlink(),
                         'scripts/ is copied, not linked: a tree has to be able to patch them')

    def test_repository_metadata_stays_out(self):
        ctx = self.assemble()
        self.assertFalse((ctx.tree / '.git').exists(),
                         '.git is repository metadata; a tree never needs it')

    def test_package_module_still_lands_at_the_root(self):
        ctx = self.assemble()
        self.assertTrue((ctx.tree / 'package' / 'Board.c').is_file(),
                        'the module directory rule has to keep working alongside the carry rule')


if __name__ == '__main__':
    unittest.main()
