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


    def test_z_surface_newton_step_is_initialised_and_bounded_symmetrically(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            grid_dir = root / "grids" / "grid_utils"
            grid_dir.mkdir(parents=True)
            source_file = grid_dir / "find_Z_surface.f90"
            source_file.write_text(
                "subroutine find_Z_surface(node_list,element_list,surface_list,j_surf,Z_find,i_elm_find,s_find,t_find,st_find,i_find)\n"
                "implicit none\n"
                "integer :: i, i_find, j_surf\n"
                "real*8 :: Z_find, delta_t, dZZg1_dt, ZZg1\n"
                "      if (dZZg1_dt .ne. 0.d0)  delta_t = - (ZZg1-Z_find) / (dZZg1_dt)\n"
                "\n"
                "      if (delta_t .le. 0.25) t = t + delta_t\n"
                "return\n"
                "end subroutine find_Z_surface\n",
                encoding="utf-8",
            )

            jorek._apply_find_z_surface_newton_fix(root)
            patched = source_file.read_text(encoding="utf-8")
            self.assertIn("JOREK_SUITE_Z_SURFACE_NEWTON_FIX_V1", patched)
            self.assertIn("delta_t = 0.d0", patched)
            self.assertIn(
                "if (abs(delta_t) .le. 0.25d0) t = t + delta_t",
                patched)
            self.assertNotIn("if (delta_t .le. 0.25)", patched)
            self.assertIn("find_Z_surface found no intersection", patched)

            jorek._apply_find_z_surface_newton_fix(root)
            self.assertEqual(source_file.read_text(encoding="utf-8"), patched)


    def test_z_surface_newton_fix_matches_pinned_jorek_source_checkout_when_available(self) -> None:
        upstream = Path("/tmp/jorek-base/grids/grid_utils/find_Z_surface.f90")
        if not upstream.is_file():
            self.skipTest("pinned JOREK source checkout not available")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            target = root / "grids" / "grid_utils" / "find_Z_surface.f90"
            target.parent.mkdir(parents=True)
            target.write_text(upstream.read_text(encoding="utf-8"), encoding="utf-8")
            jorek._apply_find_z_surface_newton_fix(root)
            patched = target.read_text(encoding="utf-8")
            self.assertIn("JOREK_SUITE_Z_SURFACE_NEWTON_FIX_V1", patched)
            self.assertIn("delta_t = 0.d0", patched)
            self.assertIn(
                "if (abs(delta_t) .le. 0.25d0) t = t + delta_t",
                patched)
            self.assertIn("find_Z_surface found no intersection", patched)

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


if __name__ == "__main__":
    unittest.main()
