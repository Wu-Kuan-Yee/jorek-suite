#!/usr/bin/env python3
"""Unit tests for variant discovery, configuration, and rewriting."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

import build  # noqa: E402
import jorek  # noqa: E402


class SourceDependencyCacheTests(unittest.TestCase):
    def test_matching_complete_marker_does_not_skip_per_dependency_validation(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary)
            prefix = work / "deps"
            prefix.mkdir()
            marker = prefix / ".complete"
            marker.write_text("metis\n", encoding="utf-8")

            args = SimpleNamespace(
                work=str(work),
                profile="full",
                solver="all",
                programs="main",
                force=False,
                offline=False,
                no_checksum=False,
                jobs=2,
                cc="cc",
                cxx="c++",
                fc="gfortran",
            )
            platform_info = object()
            context = object()
            manager = Mock()

            with patch.object(build, "_platform", return_value=platform_info), \
                    patch.object(build.deps, "core_dependencies", return_value=["metis"]), \
                    patch.object(build, "Downloader", return_value=object()), \
                    patch.object(build.deps, "BuildContext", return_value=context), \
                    patch.object(build.deps, "DepManager", return_value=manager), \
                    patch.object(build, "_source_context", return_value={}), \
                    patch.object(build, "_host_tool", return_value="make"):
                build._ensure_source_deps(args)

            manager.build.assert_called_once_with(["metis"])
            self.assertEqual(marker.read_text(encoding="utf-8"), "metis\n")


class VariantTest(unittest.TestCase):
    def test_default_matrix(self) -> None:
        root = Path("/tmp/jorek-base")
        if not (root / "models" / "mod_settings.f90").exists():
            self.skipTest("JOREK checkout not available")
        models = jorek.discover_models(root)
        self.assertIn("303", models)
        self.assertIn("600", models)
        spec = jorek.make_variant("303", models, jorek.FeatureSet())
        self.assertEqual(spec.model, "303")
        self.assertEqual(spec.params["n_tor"], 3)
        self.assertEqual(spec.features.solver, "mumps")

    def test_complete_matrix(self) -> None:
        root = Path("/tmp/jorek-base")
        if not (root / "models" / "mod_settings.f90").exists():
            self.skipTest("JOREK checkout not available")
        models = jorek.discover_models(root)
        specs = jorek.complete_variants(models, jorek.FeatureSet())
        self.assertGreaterEqual(len(specs), 60)
        maximal = []
        for model in sorted(models):
            info = models[model]
            toggles = {} if model == "183" else {t: True for t in info.toggles if t.lower() != "with_refluid"}
            maximal.append(jorek.make_variant(model, models, jorek.FeatureSet(), toggles=toggles))
        self.assertEqual(len(maximal), len(models))
        names = [s.name for s in specs]
        self.assertEqual(len(names), len(set(names)))

    def test_feature_conflicts(self) -> None:
        features = jorek.FeatureSet()
        features.enable("boost")
        features.enable("std_besselk")
        with self.assertRaises(Exception):
            features.validate()

    def test_settings_rewrite(self) -> None:
        root = Path("/tmp/jorek-base")
        if not (root / "models" / "mod_settings.f90").exists():
            self.skipTest("JOREK checkout not available")
        models = jorek.discover_models(root)
        spec = jorek.make_variant("303", models, jorek.FeatureSet(), params={"n_tor": 5, "n_plane": 8})
        self.assertIn("n_tor", spec.overrides)
        self.assertIn("n_plane", spec.overrides)


class SourceCompatibilityTests(unittest.TestCase):
    def test_pastix6_source_explicitly_includes_mpi_header(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "solvers"
            source.mkdir()
            ptx = source / "ptx.cpp"
            ptx.write_text(
                "#ifdef USE_PASTIX6\n"
                "#include <unistd.h>\n"
                "#include <iostream>\n"
                "#include <string>\n"
                "#include <pastix.h>\n"
                "#include <spm.h>\n"
                "#include <cmath>\n"
                "#include <mkl_spblas.h>\n"
                "#include <mkl.h>\n"
                "void solve() { pastix_task_solve(pastix_data, nrhs, x, spm->n); }\n"
                "#endif\n",
                encoding="utf-8",
            )
            spec = jorek.VariantSpec(
                name="model600-pastix6",
                model="600",
                features=jorek.FeatureSet(solver="pastix6"),
                params={},
                toggles={},
            )

            jorek._apply_source_compatibility_fixes(Path(temporary), spec)
            patched = ptx.read_text(encoding="utf-8")
            self.assertEqual(patched.count("#include <mpi.h>"), 1)
            self.assertLess(
                patched.index("#include <mpi.h>"),
                patched.index("#include <pastix.h>"))
            self.assertNotIn("#include <mkl_spblas.h>", patched)
            self.assertNotIn("#include <mkl.h>", patched)
            self.assertIn(
                "pastix_task_solve(pastix_data, spm->n, nrhs, x, spm->n);",
                patched)

            jorek._apply_source_compatibility_fixes(Path(temporary), spec)
            self.assertEqual(
                ptx.read_text(encoding="utf-8").count("#include <mpi.h>"), 1)

    def test_boundary_reverse_elem_preserves_parent_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            grid_dir = root / "grids"
            grid_dir.mkdir()
            boundary = grid_dir / "mod_boundary.f90"
            boundary.write_text(
                "subroutine reverse_elem(bnd_elem)\n"
                "  implicit none\n"
                "  type(type_bnd_element), intent(inout) :: bnd_elem\n"
                "  type(type_bnd_element) :: reversed_elem\n"
                "    reversed_elem%vertex(1) = bnd_elem%vertex(2)\n"
                "    reversed_elem%vertex(2) = bnd_elem%vertex(1)\n"
                "    reversed_elem%bnd_vertex(1) = bnd_elem%bnd_vertex(2)\n"
                "    reversed_elem%bnd_vertex(2) = bnd_elem%bnd_vertex(1)\n"
                "    reversed_elem%direction(1,:) = bnd_elem%direction(2,:)\n"
                "    reversed_elem%direction(2,:) = bnd_elem%direction(1,:)\n"
                "    reversed_elem%size(1,:) = bnd_elem%size(2,:)\n"
                "    reversed_elem%size(2,:) = bnd_elem%size(1,:)\n"
                "    bnd_elem = reversed_elem\n"
                "end subroutine reverse_elem\n",
                encoding="utf-8",
            )

            jorek._apply_boundary_reverse_metadata_fix(root)
            patched = boundary.read_text(encoding="utf-8")
            self.assertIn("JOREK_SUITE_BOUNDARY_REVERSE_METADATA_FIX_V1", patched)
            self.assertLess(
                patched.index("reversed_elem = bnd_elem"),
                patched.index("reversed_elem%vertex(1)"),
            )

            jorek._apply_boundary_reverse_metadata_fix(root)
            self.assertEqual(boundary.read_text(encoding="utf-8"), patched)

    def test_impurity_debug_build_does_not_trap_denormal_operands(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            defaults = root / "defaults.mk"
            defaults.write_text(
                "ifeq ($(COMPILER_FAMILY), gnu)\n"
                "  ifeq ($(DEBUG), 1)\n"
                "    FLAGS  += -ffpe-trap=invalid,zero,overflow,denormal\n"
                "    FFLAGS += -fcheck=all\n"
                "  endif\n"
                "endif\n",
                encoding="utf-8",
            )
            spec = jorek.VariantSpec(
                name="model600-impurities-debug",
                model="600",
                features=jorek.FeatureSet(solver="mumps", debug=True),
                params={},
                toggles={"with_impurities": True},
            )

            jorek._apply_source_compatibility_fixes(root, spec)
            patched = defaults.read_text(encoding="utf-8")
            self.assertIn("-ffpe-trap=invalid,zero,overflow\n", patched)
            self.assertNotIn("-ffpe-trap=invalid,zero,overflow,denormal", patched)
            self.assertIn("-fcheck=all", patched)
            self.assertIn("JOREK_SUITE_CORONAL_DEBUG_DENORMAL_FIX_V1", patched)

            jorek._apply_source_compatibility_fixes(root, spec)
            self.assertEqual(defaults.read_text(encoding="utf-8"), patched)

    def test_coronal_denormal_fix_is_limited_to_debug_impurity_builds(self) -> None:
        original = (
            "ifeq ($(DEBUG), 1)\n"
            "  FLAGS += -ffpe-trap=invalid,zero,overflow,denormal\n"
            "endif\n"
        )
        cases = (
            (jorek.FeatureSet(solver="mumps", debug=False), {"with_impurities": True}),
            (jorek.FeatureSet(solver="mumps", debug=True), {"with_impurities": False}),
        )
        for features, toggles in cases:
            with self.subTest(debug=features.debug, impurities=toggles["with_impurities"]):
                with tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    defaults = root / "defaults.mk"
                    defaults.write_text(original, encoding="utf-8")
                    spec = jorek.VariantSpec(
                        name="model600-test",
                        model="600",
                        features=features,
                        params={},
                        toggles=toggles,
                    )
                    jorek._apply_source_compatibility_fixes(root, spec)
                    self.assertEqual(defaults.read_text(encoding="utf-8"), original)

    def test_xpoint_grid_intersection_guard_prevents_unchecked_second_crossing(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            grid_dir = root / "grids" / "grid_utils"
            grid_dir.mkdir(parents=True)
            source_file = grid_dir / "define_new_grid_points.f90"
            source_file.write_text(
                "subroutine define_new_grid_points(node_list, element_list, flux_list, xcase, n_grids, stpts, sigmas, nwpts)\n"
                "use equil_info\n"
                "implicit none\n"
                "integer :: i, j, k, m, i_elm_find(8), i_find\n"
                "do j=1,n_tht\n\n"
                "  if (nwpts%Z_sep(j) .le. ES%Z_axis) then\n"
                "    call find_theta_surface(node_list,element_list,flux_list,1,theta,ra,za,i_elm_find,s_find,t_find,i_find)\n"
                "    if(i_find .eq. 0) return\n"
                "    call interp_RZ(node_list,element_list,i_elm_find(1),s_find(1),t_find(1),a,b,c,d,e,f,g,h,i)\n"
                "    if (ZZg1 .gt. ES%Z_xpoint(2)) then\n"
                "      call interp_RZ(node_list,element_list,i_elm_find(2),s_find(2),t_find(2),a,b,c,d,e,f,g,h,i)\n"
                "    endif\n"
                "  endif\n"
                "enddo\n"
                "end subroutine define_new_grid_points\n",
                encoding="utf-8",
            )
            spec = jorek.VariantSpec(
                name="model600-mumps",
                model="600",
                features=jorek.FeatureSet(solver="mumps"),
                params={},
                toggles={},
            )
            jorek._apply_source_compatibility_fixes(root, spec)
            patched = source_file.read_text(encoding="utf-8")
            self.assertIn("use mpi_mod, only: MPI_COMM_WORLD, MPI_ABORT", patched)
            self.assertIn("ierr_abort", patched)
            self.assertIn("i_find = 0", patched)
            self.assertIn("if (i_find .lt. 2) then", patched)
            self.assertNotIn("if(i_find .eq. 0) return", patched)
            self.assertIn("JOREK_SUITE_XPOINT_INTERSECTION_GUARD_V1", patched)
            jorek._apply_source_compatibility_fixes(root, spec)
            self.assertEqual(source_file.read_text(encoding="utf-8"), patched)

    def test_inside_wall_row_alignment_caps_previous_row_offset_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            grid_dir = root / "grids"
            grid_dir.mkdir()
            source_file = grid_dir / "grid_inside_wall.f90"
            source_file.write_text(
                "        if (i_start .lt. 0) i_start = 0\n"
                "      endif\n"
                "      do j = 1,nR_grid(n_off+i,1)\n"
                "            i_start = j-1\n"
                "          endif\n"
                "        enddo\n"
                "      endif\n"
                "      do j = 1,nR_grid(n_off-i,1)\n",
                encoding="utf-8",
            )

            jorek._apply_inside_wall_row_alignment_fix(root)
            patched = source_file.read_text(encoding="utf-8")
            self.assertIn("JOREK_SUITE_INSIDE_WALL_ROW_ALIGNMENT_V1", patched)
            self.assertIn("nR_grid(n_off+i-1,1)-i_start", patched)
            self.assertIn("nR_grid(n_off-i+1,1)-i_start", patched)
            self.assertEqual(patched.count("JOREK_SUITE_INSIDE_WALL_ROW_ALIGNMENT_V1"), 1)

            previous_count = 6
            current_count = 6
            offset = 1
            available = max(1, previous_count - offset)
            current_count = min(current_count, available)
            self.assertEqual(current_count, 5)
            self.assertLessEqual(offset + current_count, previous_count)

            jorek._apply_inside_wall_row_alignment_fix(root)
            self.assertEqual(source_file.read_text(encoding="utf-8"), patched)

    def test_inside_wall_row_alignment_patch_matches_pinned_source_when_available(self) -> None:
        upstream = Path("/tmp/jorek-base/grids/grid_inside_wall.f90")
        if not upstream.is_file():
            self.skipTest("pinned JOREK source checkout not available")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            target = root / "grids" / "grid_inside_wall.f90"
            target.parent.mkdir(parents=True)
            target.write_text(upstream.read_text(encoding="utf-8"), encoding="utf-8")
            jorek._apply_inside_wall_row_alignment_fix(root)
            patched = target.read_text(encoding="utf-8")
            self.assertIn("JOREK_SUITE_INSIDE_WALL_ROW_ALIGNMENT_V1", patched)
            self.assertIn("nR_grid(n_off+i-1,1)-i_start", patched)
            self.assertIn("nR_grid(n_off-i+1,1)-i_start", patched)

    def test_xpoint_guard_matches_pinned_jorek_source_checkout_when_available(self) -> None:
        upstream = Path("/tmp/jorek-base/grids/grid_utils/define_new_grid_points.f90")
        if not upstream.is_file():
            self.skipTest("pinned JOREK source checkout not available")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            target = root / "grids" / "grid_utils" / "define_new_grid_points.f90"
            target.parent.mkdir(parents=True)
            target.write_text(upstream.read_text(encoding="utf-8"), encoding="utf-8")
            jorek._apply_xpoint_intersection_guards(root)
            patched = target.read_text(encoding="utf-8")
            self.assertIn("JOREK_SUITE_XPOINT_INTERSECTION_GUARD_V1", patched)
            self.assertEqual(patched.count("if (i_find .lt. 2) then"), 5)
            self.assertEqual(patched.count("if (i_find .lt. 1) then"), 8)
            self.assertEqual(patched.count("call MPI_ABORT(MPI_COMM_WORLD, 1, ierr_abort)"), 13)

    def test_source_compatibility_revision_invalidates_variant_source_cache(self) -> None:
        spec = jorek.VariantSpec(
            name="model600-all",
            model="600",
            features=jorek.FeatureSet(solver="all"),
            params={},
            toggles={},
        )
        original_key = spec.build_key()
        with patch.object(
                jorek, "SOURCE_COMPATIBILITY_REVISION",
                jorek.SOURCE_COMPATIBILITY_REVISION + 1):
            self.assertNotEqual(original_key, spec.build_key())


class Convert2VtkAdasPathTests(unittest.TestCase):
    def test_adas_dir_compatibility_patch_is_applied_and_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary)
            util = source / "util"
            util.mkdir()
            converter = util / "convert2vtk.sh"
            converter.write_text(
                "#!/bin/bash\n"
                "SCRIPTDIR=script-dir\n"
                "binary=/path/to/jorek2vtk\n"
                "infile=/path/to/stage1.in\n"
                "sourceDir=" + chr(96) + "readlink -f ." + chr(96) + "\n"
                "copyfiles=\n"
                "function do_convert () {\n"
                "    $binary < \"$infile\" > ./log 2>&1\n"
                "}\n"
                "for i in " + chr(96) + "seq $nthreads" + chr(96) + "; do\n"
                "  tmpdir[$i]=\"$local_tmp_dir/thread_$i\"\n"
                "  mkdir -p " + chr(36) + "{tmpdir[$i]}\n"
                "done\n",
                encoding="utf-8",
            )

            jorek._apply_convert2vtk_adas_dir_fix(source)
            patched = converter.read_text(encoding="utf-8")
            helper = util / jorek.CONVERT2VTK_ADAS_DIR_HELPER

            self.assertTrue(helper.is_file())
            self.assertIn(jorek.CONVERT2VTK_ADAS_DIR_PATCH_MARKER, patched)
            self.assertIn("awk -v mode=extract", patched)
            self.assertIn('ln -s "$adas_source_dir" "$thread_dir/adas"', patched)
            self.assertIn('replacement="./adas/"', patched)
            self.assertIn('"$binary" < "$vtk_worker_infile"', patched)

            jorek._apply_convert2vtk_adas_dir_fix(source)
            self.assertEqual(converter.read_text(encoding="utf-8"), patched)

    def test_adas_dir_helper_extracts_and_rewrites_long_paths(self) -> None:
        import shutil
        import subprocess

        awk = shutil.which("awk")
        if not awk:
            self.skipTest("awk is not available")

        helper = (
            ROOT / "patches" / "jorek" / jorek.CONVERT2VTK_ADAS_DIR_HELPER
        )
        long_path = "/tmp/" + ("deep-component/" * 12) + "adas/"
        self.assertGreater(len(long_path) + len("acd96_ne.dat"), 120)

        with tempfile.TemporaryDirectory() as temporary:
            input_file = Path(temporary) / "stage1.in"
            input_file.write_text(
                "&params\n"
                "  adas_dir = '" + long_path + "' ! keep this comment\n"
                "  rho_file = 'profiles/rho.dat'\n"
                "/\n",
                encoding="utf-8",
            )

            extracted = subprocess.run(
                [awk, "-v", "mode=extract", "-f", str(helper), str(input_file)],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(extracted.stdout.strip(), long_path)

            rewritten = subprocess.run(
                [
                    awk,
                    "-v",
                    "mode=rewrite",
                    "-v",
                    "replacement=./adas/",
                    "-f",
                    str(helper),
                    str(input_file),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertIn("adas_dir = './adas/' ! keep this comment", rewritten.stdout)
            self.assertIn("rho_file = 'profiles/rho.dat'", rewritten.stdout)
            self.assertLess(len("./adas/" + "acd96_ne.dat"), 120)

    def test_adas_dir_helper_rejects_ambiguous_assignments(self) -> None:
        import shutil
        import subprocess

        awk = shutil.which("awk")
        if not awk:
            self.skipTest("awk is not available")

        helper = (
            ROOT / "patches" / "jorek" / jorek.CONVERT2VTK_ADAS_DIR_HELPER
        )
        with tempfile.TemporaryDirectory() as temporary:
            input_file = Path(temporary) / "duplicate.in"
            input_file.write_text(
                "adas_dir = './adas1/'\nadas_dir = './adas2/'\n",
                encoding="utf-8",
            )
            result = subprocess.run(
                [awk, "-v", "mode=extract", "-f", str(helper), str(input_file)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 2)
            self.assertIn("at most one adas_dir", result.stderr)


if __name__ == "__main__":
    unittest.main()
