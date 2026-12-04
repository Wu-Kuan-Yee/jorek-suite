#!/usr/bin/env python3
"""Tests for staged magnetic-axis and Jacobian validation fixes."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import jorek  # noqa: E402


class AxisJacobianPatchTests(unittest.TestCase):
    def test_legacy_nonpositive_jacobian_patch_is_upgraded(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            check = root / "grids" / "grid_utils" / "check_grid.f90"
            check.parent.mkdir(parents=True)
            check.write_text(
                "integer             :: ielm, ivert, idof, ms, mt\n"
                "logical             :: problem_found\n"
                "problem_found = .false.\n"
                "  ! JOREK_SUITE_NONPOSITIVE_JACOBIAN_CHECK_V1\n"
                "  ! The generated grid has positive orientation; an element with an\n"
                "  ! everywhere-negative Jacobian is inverted even if no sign change occurs.\n"
                "  if ( xjac_min .le. 0.d0 ) then\n"
                "    write(*,*) 'ERROR in check_grid: Jacobian is non-positive or changes sign inside element!'\n"
                "    write(*,'(1x,a,i7,a,f9.4,a,f9.4)') 'Element ', ielm, ' near R=',x_g, ' Z=', y_g\n"
                "    write(*,*) xjac_min, xjac_max\n"
                "    problem_found = .true.\n"
                "  end if\n",
                encoding="utf-8",
            )
            jorek._apply_axis_jacobian_safety_fix(root)
            result = check.read_text(encoding="utf-8")
            self.assertIn("JOREK_SUITE_JACOBIAN_ORIENTATION_CONSISTENCY_V2", result)
            self.assertNotIn("JOREK_SUITE_NONPOSITIVE_JACOBIAN_CHECK_V1", result)
            self.assertIn("grid_orientation = 0", result)
            self.assertIn("element_orientation .ne. grid_orientation", result)


    def test_axis_node_extremum_and_jacobian_guards_are_applied_idempotently(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            axis = root / "diagnostics" / "find_axis.f90"
            axis.parent.mkdir(parents=True)
            axis.write_text(
                "real*8  :: x(2), s, t, xerr, ferr, s_axis_init, t_axis_init\n"
                "real*8  :: R0, Z0, search_radius\n"
                "logical :: found_axis, axis_in_rst_file, restarting_now, GS_equil_phase\n"
                "ifail        = 1\nij_axis      = 1 \npsi_axis     = 1.d20\n"
                + """  if (ifail .ne. 0 ) then      ! --- if Newton's method failed, exclude element in next search
    include_pt(i_elm_axis,:,:) = .false.
  else
    found_axis = .true.
    s_axis     = s
    t_axis     = t
    exit
  endif
"""
                + """if (.not. found_axis) then    ! --- if all the attempts to find axis failed, the axis is the initial solution
  s_axis     = s_axis_init
  t_axis     = t_axis_init
  i_elm_axis = i_elm_axis_init
endif
""",
                encoding="utf-8",
            )

            grid = root / "grids" / "grid_xpoint.f90"
            grid.parent.mkdir(parents=True)
            call_pair = (
                "call find_axis(my_id,node_list,element_list,psi_axis,R_axis,Z_axis,i_elm_axis,s_axis,t_axis,ifail)\n"
                "\n"
                "call find_xpoint(my_id,node_list,element_list,psi_xpoint,R_xpoint,Z_xpoint,i_elm_xpoint,s_xpoint,t_xpoint,xcase,ifail)"
            )
            grid.write_text(
                "integer             :: i_elm_axis, i_elm_xpoint(2), i_elm_find(8), i_sep, i_max, i_find, npl, ifail\n"
                + call_pair + "\n\n" + call_pair + "\n",
                encoding="utf-8",
            )

            check = root / "grids" / "grid_utils" / "check_grid.f90"
            check.parent.mkdir(parents=True)
            check.write_text(
                "integer             :: ielm, ivert, idof, ms, mt\n"
                "logical             :: problem_found\n"
                "problem_found = .false.\n"
                "  if ( xjac_min * xjac_max < 0.d0 ) then\n"
                "    write(*,*) 'ERROR in check_grid: Jacobian changes sign inside element!'\n"
                "    write(*,'(1x,a,i7,a,f9.4,a,f9.4)') 'Element ', ielm, ' near R=',x_g, ' Z=', y_g\n"
                "    write(*,*) xjac_min, xjac_max\n"
                "    problem_found = .true.\n"
                "  end if\n",
                encoding="utf-8",
            )

            jorek._apply_axis_jacobian_safety_fix(root)
            axis_text = axis.read_text(encoding="utf-8")
            grid_text = grid.read_text(encoding="utf-8")
            check_text = check.read_text(encoding="utf-8")

            self.assertIn("JOREK_SUITE_AXIS_NODE_AND_EXTREMUM_CHECK_V1", axis_text)
            self.assertIn("node_list%node(i)%axis_node", axis_text)
            self.assertIn("deallocate(include_pt, grad_psi)", axis_text)
            self.assertIn("det_hessian .gt.", axis_text)
            self.assertIn("JOREK_SUITE_AXIS_CALL_STATUS_V1", grid_text)
            self.assertIn("ifail_axis", grid_text)
            self.assertIn("final grid has no verified collapsed magnetic axis", grid_text)
            self.assertIn("JOREK_SUITE_JACOBIAN_ORIENTATION_CONSISTENCY_V2", check_text)
            self.assertIn("grid_orientation = 0", check_text)
            self.assertIn("element_orientation .ne. grid_orientation", check_text)

            first = (axis_text, grid_text, check_text)
            jorek._apply_axis_jacobian_safety_fix(root)
            second = (
                axis.read_text(encoding="utf-8"),
                grid.read_text(encoding="utf-8"),
                check.read_text(encoding="utf-8"),
            )
            self.assertEqual(first, second)


if __name__ == "__main__":
    unittest.main()
