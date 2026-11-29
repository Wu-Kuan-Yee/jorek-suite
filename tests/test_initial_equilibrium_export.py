#!/usr/bin/env python3
"""Regression tests for single-writer initial equilibrium restart export."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import jorek


ORIGINAL = """        if (.not. freeboundary) then
          fileout = 'jorek_equil_rz'
          call export_restart(node_list, element_list, fileout)
        end if
"""
EXPECTED = """        if (.not. freeboundary) then
          ! Only the root rank owns the complete equilibrium state.
          if (my_id == 0) then
            fileout = 'jorek_equil_rz'
            call export_restart(node_list, element_list, fileout)
          end if
          call MPI_Barrier(MPI_COMM_WORLD,ierr)
        end if
"""


class InitialEquilibriumExportTests(unittest.TestCase):
    def test_patch_is_scoped_and_idempotent(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "jorek2_main.f90"
            other = "    call export_restart(node_list, element_list, fileout)\n"
            source.write_text(ORIGINAL + other, encoding="utf-8")
            jorek._apply_initial_equilibrium_export_fix(root)
            self.assertEqual(source.read_text(encoding="utf-8"), EXPECTED + other)
            jorek._apply_initial_equilibrium_export_fix(root)
            self.assertEqual(source.read_text(encoding="utf-8"), EXPECTED + other)

    def test_source_checkout_is_not_modified(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            checkout = root / "checkout"
            staged = root / "staged"
            checkout.mkdir()
            staged.mkdir()
            original = checkout / "jorek2_main.f90"
            target = staged / original.name
            original.write_text(ORIGINAL, encoding="utf-8")
            try:
                os.link(original, target)
            except OSError as exc:
                self.skipTest("hard links unavailable: %s" % exc)
            jorek._apply_initial_equilibrium_export_fix(staged)
            self.assertEqual(original.read_text(encoding="utf-8"), ORIGINAL)
            self.assertEqual(target.read_text(encoding="utf-8"), EXPECTED)
            self.assertFalse(os.path.samefile(original, target))

    def test_unknown_source_is_unchanged(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "jorek2_main.f90"
            source.write_text("! different implementation\n", encoding="utf-8")
            jorek._apply_initial_equilibrium_export_fix(root)
            self.assertEqual(source.read_text(encoding="utf-8"), "! different implementation\n")

    def test_ambiguous_source_fails_without_modification(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "jorek2_main.f90"
            source.write_text(ORIGINAL * 2, encoding="utf-8")
            with self.assertRaises(jorek.BuildError):
                jorek._apply_initial_equilibrium_export_fix(root)
            self.assertEqual(source.read_text(encoding="utf-8"), ORIGINAL * 2)

    def test_staging_applies_patch_and_invalidates_old_revision(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            checkout = root / "checkout"
            destination = root / "staged"
            (checkout / "models" / "model600").mkdir(parents=True)
            (checkout / "models" / "mod_settings.f90").touch()
            (checkout / "models" / "model600" / "mod_model_settings.f90").touch()
            (checkout / "jorek2_main.f90").write_text(ORIGINAL, encoding="utf-8")
            destination.mkdir()
            spec = jorek.VariantSpec(
                name="model600-test", model="600",
                features=jorek.FeatureSet(solver="mumps"), params={}, toggles={},
            )
            with patch.object(jorek, "SOURCE_COMPATIBILITY_REVISION", 2):
                old_key = spec.build_key()
            self.assertNotEqual(old_key, spec.build_key())
            (destination / ".jorek-variant").write_text(old_key + "\n", encoding="utf-8")
            with patch.object(jorek, "patch_settings"), patch.object(
                jorek, "_apply_source_compatibility_fixes"
            ):
                jorek.stage_source(checkout, destination, spec)
            self.assertEqual(
                (destination / "jorek2_main.f90").read_text(encoding="utf-8"), EXPECTED
            )
            self.assertEqual(
                (destination / ".jorek-variant").read_text(encoding="utf-8").strip(),
                spec.build_key(),
            )


if __name__ == "__main__":
    unittest.main()
