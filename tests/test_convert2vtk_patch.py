#!/usr/bin/env python3
"""Tests for the downstream convert2vtk namelist parser patch."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import jorek  # noqa: E402


LEGACY_PARSER = (
    'copyfiles=`grep _file $infile | grep -v \'^ *!\' | '
    'sed -e "s/^.*= *[\\"\']\\(.*\\)[\\"\'].*$/\\1/" | '
    "grep -v 'none'`"
)


class Convert2VtkPatchTests(unittest.TestCase):
    def test_patches_legacy_parser_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary)
            util = source / "util"
            util.mkdir()
            converter = util / "convert2vtk.sh"
            converter.write_text(
                "#!/bin/bash\n"
                "SCRIPTDIR=$(dirname $0)\n"
                + LEGACY_PARSER + "\n"
                + 'copyfiles="$copyfiles $@"\n',
                encoding="utf-8",
            )

            jorek._apply_convert2vtk_extra_files_fix(source)
            patched = converter.read_text(encoding="utf-8")
            helper = util / jorek.CONVERT2VTK_EXTRA_FILES_HELPER

            self.assertIn(jorek.CONVERT2VTK_EXTRA_FILES_PATCH_MARKER, patched)
            self.assertIn('awk -f "$SCRIPTDIR/jorek_suite_extra_files.awk" "$infile"', patched)
            self.assertNotIn("grep _file $infile", patched)
            self.assertTrue(helper.is_file())

            first_patch = patched
            first_helper = helper.read_text(encoding="utf-8")
            jorek._apply_convert2vtk_extra_files_fix(source)
            self.assertEqual(converter.read_text(encoding="utf-8"), first_patch)
            self.assertEqual(helper.read_text(encoding="utf-8"), first_helper)

    def test_parser_ignores_comments_and_supports_indexed_file_variables(self) -> None:
        awk = shutil.which("awk")
        if not awk:
            self.skipTest("awk is not installed")
        helper = ROOT / "patches" / "jorek" / "convert2vtk_extra_files.awk"
        fixture = (
            "T_file = 'profiles/t.dat' ! for 2T also set Te_file='wrong/te.dat'\n"
            "n_spi = 100 ! Must match line count of spi_plume_file\n"
            "! Ti_file = 'wrong/ti.dat'\n"
            'spi_plume_file( 1) = "profiles/spi_plume_116188_long.dat" ! comment\n'
            'R_Z_psi_bnd_file = "none"\n'
            "wall_file = 'profiles/wall!test.dat' ! bang in path is literal\n"
            "quoted_file = 'profiles/with''quote.dat'\n"
            'other = "unrelated_file = \'not-a-file.dat\'"\n'
        )
        with tempfile.TemporaryDirectory() as temporary:
            infile = Path(temporary) / "stage1_equilibrium.in"
            infile.write_text(fixture, encoding="utf-8")
            result = subprocess.run(
                [awk, "-f", str(helper), str(infile)],
                check=True,
                capture_output=True,
                text=True,
            )

        self.assertEqual(
            result.stdout.splitlines(),
            [
                "profiles/t.dat",
                "profiles/spi_plume_116188_long.dat",
                "profiles/wall!test.dat",
                "profiles/with'quote.dat",
            ],
        )

    def test_cached_staged_source_is_patched_without_touching_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            checkout = root / "checkout"
            destination = root / "build" / "model600-test" / "src"
            (checkout / "util").mkdir(parents=True)
            (destination / "util").mkdir(parents=True)

            source_converter = checkout / "util" / "convert2vtk.sh"
            staged_converter = destination / "util" / "convert2vtk.sh"
            source_converter.write_text(
                "#!/bin/bash\n"
                "SCRIPTDIR=util\n"
                + LEGACY_PARSER + "\n"
                + "binary=/path/to/jorek2vtk\n"
                + "infile=/path/to/stage1.in\n"
                + "sourceDir=" + chr(96) + "readlink -f ." + chr(96) + "\n"
                + "function do_convert () {\n"
                + "    $binary < $infile > ./log 2>&1\n"
                + "    if [ $? -ne 0 ]; then\n"
                + "      if [ ! -f $ERROR_STOP_FILE ]; then\n"
                + "        touch $ERROR_STOP_FILE\n"
                + "        cat ./log\n"
                + "      fi\n"
                + "      return 1\n"
                + "    fi\n"
                + "    mv jorek_tmp.vtk $targetFile\n"
                + "}\n"
                + "for i in " + chr(96) + "seq $nthreads" + chr(96) + "; do\n"
                + '  tmpdir[$i]="$local_tmp_dir/thread_$i"\n'
                + "  mkdir -p " + chr(36) + "{tmpdir[$i]}\n"
                + "done\n",
                encoding="utf-8",
            )
            os.chmod(source_converter, 0o755)
            try:
                os.link(source_converter, staged_converter)
            except OSError as exc:
                self.skipTest("hard links are unavailable: %s" % exc)

            spec = jorek.VariantSpec(
                name="model600-test",
                model="600",
                features=jorek.FeatureSet(solver="mumps"),
                params={},
                toggles={},
            )
            (destination / ".jorek-variant").write_text(
                spec.build_key() + "\n", encoding="utf-8"
            )

            jorek.stage_source(checkout, destination, spec)

            self.assertIn(
                jorek.CONVERT2VTK_EXTRA_FILES_PATCH_MARKER,
                staged_converter.read_text(encoding="utf-8"),
            )
            self.assertIn(LEGACY_PARSER, source_converter.read_text(encoding="utf-8"))
            self.assertFalse(os.path.samefile(source_converter, staged_converter))
            if os.name != "nt":
                self.assertTrue(staged_converter.stat().st_mode & 0o111)
            self.assertTrue(
                (destination / "util" / jorek.CONVERT2VTK_EXTRA_FILES_HELPER).is_file()
            )

            staged_text = staged_converter.read_text(encoding="utf-8")
            self.assertIn(jorek.CONVERT2VTK_ADAS_DIR_PATCH_MARKER, staged_text)
            self.assertTrue(
                (destination / "util" / jorek.CONVERT2VTK_ADAS_DIR_HELPER).is_file()
            )



    def test_copy_path_patch_preserves_nested_relative_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            staged = root / "staged"
            util = staged / "util"
            util.mkdir(parents=True)
            converter = util / "convert2vtk.sh"
            converter.write_text(
                "#!/bin/bash\n"
                'startDir="$1"\n'
                'copyfiles="$2"\n'
                'local_tmp_dir0="$3"\n'
                "for copyfile in $copyfiles; do\n"
                "      cp $startDir/$copyfile .\n"
                "done\n",
                encoding="utf-8",
            )

            source = root / "run"
            (source / "profiles").mkdir(parents=True)
            expected = "SPI shard input\n"
            (source / "profiles" / "spi_plume.dat").write_text(
                expected, encoding="utf-8"
            )
            generated_tmp = source / "tmp_vtk_42"
            generated_tmp.mkdir()
            (generated_tmp / "vtk.nml").write_text("&vtk_params\n/\n", encoding="utf-8")
            work = root / "tmp_vtk" / "thread_1"
            work.mkdir(parents=True)

            jorek._apply_convert2vtk_copy_paths_fix(staged)
            patched = converter.read_text(encoding="utf-8")
            self.assertIn(jorek.CONVERT2VTK_COPY_PATHS_PATCH_MARKER, patched)
            self.assertIn('mkdir -p "$copy_parent"', patched)
            self.assertIn('cp -p "$startDir/$copyfile" "$copyfile"', patched)

            jorek._apply_convert2vtk_copy_paths_fix(staged)
            self.assertEqual(converter.read_text(encoding="utf-8"), patched)
            if os.name == "nt":
                self.skipTest("Bash worker-directory integration is exercised on POSIX runners")

            subprocess.run(
                [
                    "bash",
                    str(converter),
                    str(source),
                    "profiles/spi_plume.dat tmp_vtk_42/vtk.nml",
                    "tmp_vtk_42",
                ],
                cwd=work,
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                (work / "profiles" / "spi_plume.dat").read_text(encoding="utf-8"),
                expected,
            )
            self.assertEqual((work / "vtk.nml").read_text(encoding="utf-8"), "&vtk_params\n/\n")

    def test_missing_vtk_output_is_reported_without_failing_mv(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            staged = root / "staged"
            util = staged / "util"
            util.mkdir(parents=True)
            converter = util / "convert2vtk.sh"
            converter.write_text(
                "#!/bin/bash\n"
                'binary="$1"\n'
                'infile="$2"\n'
                'targetFile="$3"\n'
                'ERROR_STOP_FILE="$4"\n'
                "do_convert() {\n"
                "    $binary < $infile > ./log 2>&1\n"
                "    if [ $? -ne 0 ]; then\n"
                "      if [ ! -f $ERROR_STOP_FILE ]; then\n"
                "        touch $ERROR_STOP_FILE\n"
                "        cat ./log\n"
                '        echo "ERRORS OCCURED EXECUTING THE BINARY. SEE ABOVE."\n'
                "      fi\n"
                "      return 1\n"
                "    fi\n"
                "    mv jorek_tmp.vtk $targetFile\n"
                "}\n"
                "do_convert\n",
                encoding="utf-8",
            )

            work = root / "work"
            work.mkdir()
            fake_binary = work / "fake-jorek2vtk"
            fake_binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_binary.chmod(0o755)
            infile = work / "stage1_equilibrium.in"
            infile.write_text("", encoding="utf-8")
            target = "output.vtk"
            error_stop = "ERROR_STOP"

            jorek._apply_convert2vtk_copy_paths_fix(staged)
            patched = converter.read_text(encoding="utf-8")
            self.assertIn(jorek.CONVERT2VTK_OUTPUT_CHECK_PATCH_MARKER, patched)
            self.assertIn('[ ! -s jorek_tmp.vtk ]', patched)
            if os.name == "nt":
                self.skipTest("Bash worker-directory integration is exercised on POSIX runners")

            result = subprocess.run(
                [
                    "bash",
                    str(converter),
                    "./fake-jorek2vtk",
                    "./stage1_equilibrium.in",
                    target,
                    error_stop,
                ],
                cwd=work,
                capture_output=True,
                text=True,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertTrue((work / error_stop).is_file())
            self.assertIn("did not create a non-empty jorek_tmp.vtk", result.stdout)
            self.assertNotIn("mv:", result.stderr)
            self.assertFalse((work / target).exists())


if __name__ == "__main__":
    unittest.main()
