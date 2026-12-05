#!/usr/bin/env python3
"""Tests for the staged JOREK core flux-surface crossing fix."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import jorek  # noqa: E402


class CoreFluxCrossingPatchTests(unittest.TestCase):
    def _source_fixture(self, root: Path) -> None:
        crossing = root / "grids" / "grid_utils" / "find_crossing.f90"
        crossing.parent.mkdir(parents=True)
        crossing.write_text(
            "subroutine find_crossing(node_list,element_list,surface_list,j_surf,R_c,Z_c, &\n"
            "                         R_out,Z_out,ielm_flux,r_flux,s_flux,t_tht,ifail,gofast)\n"
            "  call find_crossing_on_surface_piece(node_list,element_list,surface_list, &\n"
            "       R_c,Z_c,R_out,Z_out,r_flux,s_flux,t_tht,ifail,gofast)\n"
            "end subroutine find_crossing\n",
            encoding="utf-8",
        )
        grid = root / "grids" / "grid_xpoint.f90"
        grid.write_text(
            "integer             :: i, j, k, l, m, n_psi, n_flux_2, n_open_2, n_tht_2, n_psi_2, i2, j2\n"
            + """do i=1,n_flux_2+n_open_2

  do j=1, n_tht_2

    do k=1,n_pieces       ! 3 line pieces per coordinate line

      R_cub1d = (/ R_polar(k,1,j), 3.d0/2.d0 *(R_polar(k,2,j)-R_polar(k,1,j)), &
                   R_polar(k,4,j), 3.d0/2.d0 *(R_polar(k,4,j)-R_polar(k,3,j))  /)
      Z_cub1d = (/ Z_polar(k,1,j), 3.d0/2.d0 *(Z_polar(k,2,j)-Z_polar(k,1,j)), &
                   Z_polar(k,4,j), 3.d0/2.d0 *(Z_polar(k,4,j)-Z_polar(k,3,j)) /)

      call find_crossing(node_list,element_list,flux_list,i,R_cub1d,Z_cub1d, &
                       RR_new(i+1,j),ZZ_new(i+1,j),ielm_flux(i+1,j),s_flux(i+1,j),t_flux(i+1,j),t_tht(i+1,j),ifail,.false.)


      if (ifail .eq. 0) then
        call interp(node_list,element_list,ielm_flux(i+1,j),1,1,s_flux(i+1,j),t_flux(i+1,j),&
                    PSg1,dPSg1_dr,dPSg1_ds,dPSg1_drs,dPSg1_drr,dPSg1_dss)

        k_cross(i+1,j) = k
        exit
      endif

    enddo

    if (ifail .ne. 0) write(*,*) ' WARNING (1) node not found (1) : ',ifail,i,j

  enddo

enddo""",
            encoding="utf-8",
        )

    def test_patch_selects_nearest_valid_crossing_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._source_fixture(root)

            jorek._apply_core_flux_crossing_fix(root)
            crossing = (root / "grids" / "grid_utils" / "find_crossing.f90").read_text(
                encoding="utf-8"
            )
            grid = (root / "grids" / "grid_xpoint.f90").read_text(encoding="utf-8")

            self.assertIn("JOREK_SUITE_CORE_CROSSING_SELECTION_V1", crossing)
            self.assertIn("find_crossing_nearest", crossing)
            self.assertIn("best_t = t_candidate", crossing)
            self.assertIn("r_candidate .lt. -segment_tol", crossing)
            self.assertIn("use mod_interp, only: interp_RZ", crossing)
            self.assertIn("residual .gt. crossing_tol", crossing)
            self.assertIn("JOREK_SUITE_CORE_FLUX_CROSSING_V1", grid)
            self.assertIn("if (i .le. n_flux_2) n_piece_try = 1", grid)
            self.assertIn("no valid core flux-surface crossing", grid)
            self.assertIn("call find_crossing_nearest", grid)

            first_crossing = crossing
            first_grid = grid
            jorek._apply_core_flux_crossing_fix(root)

            self.assertEqual(
                (root / "grids" / "grid_utils" / "find_crossing.f90").read_text(
                    encoding="utf-8"
                ),
                first_crossing,
            )
            self.assertEqual(
                (root / "grids" / "grid_xpoint.f90").read_text(encoding="utf-8"),
                first_grid,
            )



    def test_both_patches_match_pinned_jorek_source_checkout_when_available(self) -> None:
        upstream = Path("/tmp/jorek-base")
        if not upstream.is_dir():
            self.skipTest("pinned JOREK source checkout not available")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            relative_paths = (
                "grids/grid_utils/find_crossing.f90",
                "grids/grid_xpoint.f90",
                "diagnostics/find_axis.f90",
                "grids/grid_utils/check_grid.f90",
            )
            for relative in relative_paths:
                source = upstream / relative
                if not source.is_file():
                    self.skipTest("pinned JOREK source file missing: %s" % relative)
                target = root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")

            jorek._apply_core_flux_crossing_fix(root)
            jorek._apply_axis_jacobian_safety_fix(root)
            first_application = {
                relative: (root / relative).read_text(encoding="utf-8")
                for relative in relative_paths
            }
            jorek._apply_core_flux_crossing_fix(root)
            jorek._apply_axis_jacobian_safety_fix(root)
            second_application = {
                relative: (root / relative).read_text(encoding="utf-8")
                for relative in relative_paths
            }
            self.assertEqual(first_application, second_application)

            crossing = (root / relative_paths[0]).read_text(encoding="utf-8")
            grid = (root / relative_paths[1]).read_text(encoding="utf-8")
            axis = (root / relative_paths[2]).read_text(encoding="utf-8")
            check = (root / relative_paths[3]).read_text(encoding="utf-8")

            self.assertIn("JOREK_SUITE_CORE_CROSSING_SELECTION_V1", crossing)
            self.assertIn("JOREK_SUITE_CORE_FLUX_CROSSING_V1", grid)
            self.assertIn("JOREK_SUITE_AXIS_NODE_AND_EXTREMUM_CHECK_V1", axis)
            self.assertIn("JOREK_SUITE_AXIS_CALL_STATUS_V1", grid)
            self.assertIn("JOREK_SUITE_JACOBIAN_ORIENTATION_CONSISTENCY_V2", check)
            self.assertIn("grid_orientation = 0", check)
            self.assertIn("element_orientation .ne. grid_orientation", check)
            self.assertNotIn("JOREK_SUITE_NONPOSITIVE_JACOBIAN_CHECK_V1", check)


    def test_generated_fortran_routine_compiles_with_gfortran(self) -> None:
        compiler = shutil.which("gfortran")
        if compiler is None:
            self.skipTest("gfortran is not installed")

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._source_fixture(root)
            jorek._apply_core_flux_crossing_fix(root)

            crossing = (root / "grids" / "grid_utils" / "find_crossing.f90").read_text(
                encoding="utf-8"
            )
            marker = "! JOREK_SUITE_CORE_CROSSING_SELECTION_V1"
            self.assertEqual(crossing.count(marker), 1)
            generated_routine = crossing.split(marker, 1)[1]

            # Compile the exact generated routine against minimal declarations
            # for JOREK's data types and interpolation interfaces. This catches
            # Fortran semantic errors (notably case-insensitive name collisions)
            # that text-based patch assertions cannot detect.
            stubs = """\
module data_structure
  implicit none
  type :: type_node_list
    integer :: unused
  end type type_node_list
  type :: type_element_list
    integer :: unused
  end type type_element_list
  type :: type_flux_surface
    integer :: n_pieces
    integer, allocatable :: elm(:)
  end type type_flux_surface
  type :: type_surface_list
    type(type_flux_surface), allocatable :: flux_surfaces(:)
  end type type_surface_list
end module data_structure

module mod_interp
  use data_structure
  implicit none
contains
  subroutine interp_RZ(node_list, element_list, element_index, radial_param, &
                       poloidal_param, radial_position, vertical_position)
    type(type_node_list), intent(in) :: node_list
    type(type_element_list), intent(in) :: element_list
    integer, intent(in) :: element_index
    real*8, intent(in) :: radial_param, poloidal_param
    real*8, intent(out) :: radial_position, vertical_position
    radial_position = 0.d0
    vertical_position = 0.d0
  end subroutine interp_RZ
end module mod_interp

subroutine find_crossing_on_surface_piece(node_list, element_list, surface, piece, &
                                           R_c, Z_c, R_out, Z_out, r_flux, s_flux, &
                                           t_tht, ifail, gofast)
  use data_structure
  implicit none
  type(type_node_list), intent(in) :: node_list
  type(type_element_list), intent(in) :: element_list
  type(type_flux_surface), intent(in) :: surface
  integer, intent(in) :: piece
  real*8, intent(inout) :: R_c(4), Z_c(4), R_out, Z_out
  real*8, intent(inout) :: r_flux, s_flux, t_tht
  integer, intent(inout) :: ifail
  logical, intent(in) :: gofast
  ifail = 1
end subroutine find_crossing_on_surface_piece

subroutine CUB1D(y1, dy1, y2, dy2, t, value, derivative)
  implicit none
  real*8, intent(in) :: y1, dy1, y2, dy2, t
  real*8, intent(out) :: value, derivative
  value = 0.d0
  derivative = 0.d0
end subroutine CUB1D
"""
            source = root / "compile_core_crossing.f90"
            source.write_text(stubs + marker + generated_routine, encoding="utf-8")

            result = subprocess.run(
                [compiler, "-fsyntax-only", "-ffree-line-length-none", str(source)],
                cwd=root,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                result.returncode,
                0,
                "gfortran rejected the generated core-crossing routine:\n"
                + result.stdout
                + result.stderr,
            )



if __name__ == "__main__":
    unittest.main()
