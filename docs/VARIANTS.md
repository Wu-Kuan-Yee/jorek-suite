# Variants, features, and hard-coded parameters

## Models

The current JOREK tree contains these models:

```
001 002 003 004 180 183 199 303 305 306 307 333
401 500 501 502 600 710 711 712 750
```

`build.py` enumerates `models/modelNNN` directories and is not hard-coded to
this list; new models are discovered automatically.  The model number is
compiled into the binary as `JOREK_MODEL` and selected by the executable name
(`jorek_model303`).

## Model families

For families, the extension flags are Fortran `parameter` logicals in
`models/modelNNN/mod_model_settings.f90`.  The complete matrix toggles:

| Model | Extensions |
| --- | --- |
| 180, 183 | `with_TiTe`, `with_vpar` |
| 600 | `with_TiTe`, `with_vpar`, `with_rho`, `with_neutrals`, `with_impurities` |
| 750 | `with_TiTe`, `with_neutrals`, `with_impurities` |

`--matrix maximal` builds one binary per model with every supported extension
enabled at once.  `--matrix complete` enumerates the Cartesian product of the
supported toggles (65 variants in the current tree).

`with_refluid` is declared by 600 but explicitly marked unsupported in the
source and is therefore not enumerated.  It can still be forced with
`--enable`-style parameter editing if the code is updated.

## Feature names

| Name | Makefile switch | Notes |
| --- | --- | --- |
| `hdf5` | `USE_HDF5` | parallel HDF5, Fortran and HL interfaces |
| `fftw` | `USE_FFTW` | required for the FFT element-matrix path |
| `boost` | `USE_BOOST` | Boost.Math Bessel K |
| `std_besselk` | `USE_STD_BESSELK` | alternative, mutually exclusive with `boost` |
| `block` | `USE_BLOCK` | block matrix assembly |
| `direct` | `USE_DIRECT_CONSTRUCTION` | direct matrix construction |
| `quadtree` | `USE_QUADTREE` | quadtree neighbour search |
| `no_tree` | `USE_NO_TREE` | linear search; mutually exclusive with `quadtree` |
| `complex_precond` | `USE_COMPLEX_PRECOND` | complex preconditioner |
| `int64` | `USE_INTSIZE64` | 64-bit integer indices |
| `taskloop` | `USE_TASKLOOP` | OpenMP task loops in particle post-processing |
| `domm` | `USE_DOMM` | Dommaschk potentials |
| `ext_field` | `USE_EXT_FIELD` | external field; mutually exclusive with `domm` |
| `bicgstab` | `USE_BICGSTAB` | Krylov method; otherwise GMRES |
| `jec` | `JECCD` | ECCD current |
| `jec2diag` | `JEC2DIAG` | ECCD diagnostics |
| `imas` | `USE_IMAS` | requires `--ima-root` |
| `catalyst` | `USE_CATALYST` | requires `--catalyst-root` |
| `debug` | `DEBUG=1` | bounds checks, backtraces, `-O0` |

Solver backends are selected separately with `--solver`:

```
mumps  pastix6  pastix5  strumpack  wsmp  hips  all  none
```

PaStiX 5 and PaStiX 6 cannot be combined.  MUMPS, PaStiX 6, and STRUMPACK can
coexist in one executable; JOREK selects the backend from the input namelist
(`use_mumps`, `use_pastix`, `use_strumpack`).

## Source compatibility fixes

The builder stages a private copy of the JOREK source tree and applies narrowly
scoped compatibility fixes before compiling it. These fixes are versioned as
part of each variant's source-cache key, so changing a fix automatically
invalidates an older staged source tree.

For PaStiX 6 builds, the staged `solvers/ptx.cpp` explicitly includes
`<mpi.h>`. That translation unit uses `MPI_Fint`, `MPI_Comm`,
`MPI_Comm_rank`, and `MPI_Allreduce` directly; it must not rely on
PaStiX/SPM headers to expose MPI declarations transitively. The MPI include
directory is supplied by the generated `Makefile.inc`. The same compatibility
step removes MKL-only headers when using the OpenBLAS dependency stack and
adapts the PaStiX 6.3 `pastix_task_solve` signature.

### Impurity coronal-equilibrium debug floating-point traps

For debug builds with `with_impurities` enabled, the staged GNU
`defaults.mk` removes only `denormal` from
`-ffpe-trap=invalid,zero,overflow,denormal`. ADAS coronal-equilibrium
calculations can produce physically negligible subnormal charge-state
populations during interpolation; trapping a denormal operand can therefore
terminate initialization even when the release calculation proceeds. The
debug build continues to trap invalid operations, division by zero, and
overflow, and retains bounds checking, backtraces, and uninitialised-value
sentinels. Release builds and builds without impurities are unchanged.

### X-point grid intersection safety

The staged source also guards the single-/double-null grid builder against
using an uninitialised second intersection. In the affected upstream path,
`define_new_grid_points.f90` could call `interp_RZ` with
`i_elm_find(2)` after a search returned only one crossing; later Z-surface
paths also lacked a zero-crossing check. The compatibility patch validates
the returned intersection count before every corresponding interpolation and
uses `MPI_ABORT` to stop all ranks with a diagnostic rather than leaving a
partially initialised grid or raising SIGSEGV.

This is a memory-safety/failure-reporting guard only. It does not manufacture a
missing crossing, alter the equilibrium, or make an invalid X-point geometry
physically acceptable. The input boundary mode and the equilibrium still
require independent validation.

### Wall-aligned grid row-index safety

The staged grids/grid_inside_wall.f90 also caps a row's point count when
its connection to the adjacent row starts at a nonzero i_start offset.
Upstream computed the element count from the two unadjusted row lengths, even
though the element map indexed the previous row after that offset. On
narrowing or shifting wall contours this could address a node beyond the
previous row and leave an uninitialised elm_node_index entry, causing a
segmentation fault during initial-grid conversion. The patch limits the
current row to the number of nodes available after the offset and reports
each adjustment in the JOREK log. It does not alter the supplied wall contour
or equilibrium profiles.

### OpenADAS paths in VTK workers

`adas_dir` names a directory rather than an individual `*_file`, so it is not part of the converter's ordinary extra-file list. For each worker, the staged `convert2vtk.sh` resolves this directory relative to the original run directory (or accepts an absolute path), creates a worker-local `adas/` symlink, and rewrites only the worker's private input copy to use `./adas/`. This avoids truncation in the upstream OpenADAS reader's 120-character local filename buffer while leaving the original namelist and ADAS data untouched. The fix is utility-script-only and is reapplied to cached staged source trees without recompiling Fortran objects.

### Core flux-surface crossing selection

For the X-point grid's closed core surfaces, the staged source uses a dedicated
intersection search rather than accepting the first surface piece that
converges. The search scans all contour pieces, rejects roots extrapolated
outside the finite-element or radial-curve parameter ranges, recomputes the
intersection residual from both curves, and selects the valid intersection
nearest the magnetic axis along the axis-to-edge coordinate line.

The core grid builder also restricts closed surfaces to the inner polar
coordinate segment. If a valid crossing cannot be found there, grid generation
stops with the surface and poloidal indices instead of silently falling back
to an outer segment and connecting a core node to the wrong branch. Open-field
and divertor paths retain the upstream crossing routine.

The generated routine is compiled by the source-integration CI job with
GFortran against typed interface stubs. This catches Fortran semantic errors,
including case-insensitive identifier collisions, that Python text assertions
cannot detect. Changes to this patch increment the source compatibility
revision so cached staged source trees are rebuilt.

This fix addresses intersection selection; it does not modify the equilibrium,
the separatrix, or the supplied wall geometry.

### Collapsed-axis recognition and Jacobian orientation

When a flux-aligned grid marks several vertices as axis nodes and collapses
them to one coordinate, the staged `find_axis` routine now recognises that
construction directly. This avoids running a Newton search on the singular
axis ring and mistaking a nearby stationary saddle for the magnetic axis.
For non-collapsed grids, a Newton candidate is accepted only when its gradient
is sufficiently small and its Hessian is definite.

The final X-point grid check keeps the magnetic-axis and X-point failure
statuses separate. A final grid without a verified collapsed axis is rejected.

The staged `check_grid` also checks the Jacobian orientation across
the whole mesh. It rejects sign changes or zeros inside an element and rejects
an element whose orientation differs from the rest of the mesh. Either global
orientation is accepted, so a consistently reversed legacy mesh is not
rejected. This catches isolated negative-orientation cells without imposing
an arbitrary positive-sign convention.

## Hard-coded parameters

The following parameters are rewritten in `models/mod_settings.f90`:

```
n_tor n_coord_tor l_pol_domm n_period n_coord_period n_plane n_order
n_nodes_max n_elements_max n_boundary_max n_pieces_max
```

Use `--set NAME=VALUE` for a single value and `--param-grid NAME=V1,V2` for a
Cartesian grid across several parameters.  Validation enforces:

* `n_order` odd;
* `n_plane >= 2 * (n_tor - 1)`.

A variant with non-default parameters gets a suffix such as
`model303-n_tor5-n_plane8-mumps`.  At run time, `--params n_tor=5,n_plane=8`
selects it.  The manifest records the complete parameter set, not only the
diff.

## Program sets

* `main` — the model executable (`jorek_modelNNN`) only;
* `most` — the curated `most` list from JOREK's Makefile plus the main program;
* `all` — the upstream `all` target plus the main program (may be large and
  includes `eqdsk2jorek`, which needs Dierckx);
* `list` — print the `most` set without building.

Each executable is a separate program in the suite.  `--program jorek2vtk`
selects a diagnostic; `jorek2_main` is the default alias for the model main
program.
