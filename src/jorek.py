#!/usr/bin/env python3
"""JOREK model/feature matrix, configuration generation, and builders."""

from __future__ import annotations

import itertools
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from common import (
    BuildError,
    PlatformInfo,
    copy_tree,
    ensure_dir,
    git_describe,
    output,
    read_text,
    run,
    sha256_file,
    which,
    write_text,
)


def _captured_run(argv: Sequence[str], merge_stderr: bool = False):
    """Capture a probe command and surface its complete output in Build Studio."""
    command = [str(item) for item in argv]
    studio_mode = os.environ.get("JOREK_BUILD_STUDIO_EVENTS") == "1"
    if not studio_mode:
        return subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if merge_stderr else subprocess.DEVNULL,
            check=False,
        )

    result = subprocess.run(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    print("  + " + shlex.join(command), flush=True)
    binary_stdout = getattr(sys.stdout, "buffer", None)
    for payload in (result.stdout, result.stderr):
        if not payload:
            continue
        if binary_stdout is not None:
            binary_stdout.write(payload)
            binary_stdout.flush()
        else:
            sys.stdout.write(payload.decode("utf-8", "replace"))
            sys.stdout.flush()
    combined = (
        (result.stdout or b"") + (result.stderr or b"")
        if merge_stderr else result.stdout
    )
    return subprocess.CompletedProcess(
        command, result.returncode, combined, result.stderr)


SOURCE_COMPATIBILITY_REVISION = 11

MODEL_RE = re.compile(r"model(\d{3})")
PROGRAM_RE = re.compile(r"(?im)^\s*program\s+([a-z_][a-z0-9_]*)\s*$")
MODULE_RE = re.compile(r"(?im)^\s*module\s+(?!procedure\b)([a-z_][a-z0-9_]*)\s*$")
USE_RE = re.compile(r"(?im)^\s*use\s*(?:,\s*[^:]+::)?\s*([a-z_][a-z0-9_]*)")


HARDCODED_PARAMS = (
    "n_tor", "n_coord_tor", "l_pol_domm", "n_period", "n_coord_period",
    "n_plane", "n_order", "n_nodes_max", "n_elements_max", "n_boundary_max",
    "n_pieces_max",
)

MODELS: Tuple[str, ...] = (
    "001", "002", "003", "004", "180", "183", "199", "303", "305", "306", "307",
    "333", "401", "500", "501", "502", "600", "710", "711", "712", "750",
)

FAMILY_TOGGLES: Dict[str, Tuple[str, ...]] = {
    "180": ("with_TiTe", "with_vpar"),
    "183": ("with_TiTe", "with_vpar"),
    "600": ("with_TiTe", "with_vpar", "with_rho", "with_neutrals", "with_impurities"),
    "750": ("with_TiTe", "with_neutrals", "with_impurities"),
}

#: Options that the JOREK makefile understands and that are safe to toggle
#: independently.  ``solver`` is handled separately.
BOOLEAN_FEATURES: Dict[str, Tuple[str, str]] = {
    "hdf5": ("USE_HDF5", "-DUSE_HDF5"),
    "fftw": ("USE_FFTW", "-DUSE_FFTW"),
    "boost": ("USE_BOOST", "-DUSE_BOOST"),
    "std_besselk": ("USE_STD_BESSELK", "-DUSE_STD_BESSELK"),
    "block": ("USE_BLOCK", "-DUSE_BLOCK"),
    "direct": ("USE_DIRECT_CONSTRUCTION", "-DDIRECT_CONSTRUCTION"),
    "no_tree": ("USE_NO_TREE", "-DUSE_NO_TREE"),
    "quadtree": ("USE_QUADTREE", "-DUSE_QUADTREE"),
    "complex_precond": ("USE_COMPLEX_PRECOND", "-DUSE_COMPLEX_PRECOND"),
    "int64": ("USE_INTSIZE64", "-DINTSIZE64"),
    "taskloop": ("USE_TASKLOOP", "-DUSE_TASKLOOP"),
    "domm": ("USE_DOMM", "-DUSE_DOMM"),
    "ext_field": ("USE_EXT_FIELD", "-DUSE_EXT_FIELD"),
    "bicgstab": ("USE_BICGSTAB", "-DUSE_BICGSTAB"),
    "jec": ("JECCD", "-DJECCD"),
    "jec2diag": ("JEC2DIAG", "-DJEC2DIAG"),
    "imas": ("USE_IMAS", "-DUSE_IMAS"),
    "catalyst": ("USE_CATALYST", "-DUSE_CATALYST"),
}

DEFAULT_FEATURES = {
    "hdf5": True,
    "fftw": True,
    "boost": True,
    "std_besselk": False,
    "block": True,
    "direct": True,
    "no_tree": False,
    "quadtree": True,
    "complex_precond": False,
    "int64": False,
    "taskloop": True,
    "domm": True,
    "ext_field": False,
    "bicgstab": False,
    "jec": False,
    "jec2diag": False,
    "imas": False,
    "catalyst": False,
    "murge": False,
}

SOLVERS = ("mumps", "pastix6", "pastix5", "strumpack", "wsmp", "hips")


@dataclass
class ModelInfo:
    model: str
    path: Path
    settings: Path
    text: str
    defaults: Dict[str, bool] = field(default_factory=dict)
    params: Dict[str, int] = field(default_factory=dict)
    toggles: Tuple[str, ...] = ()

    @property
    def number(self) -> int:
        return int(self.model)


def _parse_logicals(text: str) -> Dict[str, bool]:
    result = {}
    for match in re.finditer(r"(?im)^\s*logical\s*,\s*parameter\s*::\s*([a-z_][a-z0-9_]*)\s*=\s*\.(true|false)\.", text):
        result[match.group(1).lower()] = match.group(2).lower() == "true"
    return result


def _parse_integer_params(text: str) -> Dict[str, int]:
    result = {}
    for match in re.finditer(r"(?im)^\s*integer\s*,\s*parameter\s*::\s*([a-z_][a-z0-9_]*)\s*=\s*([0-9]+)", text):
        result[match.group(1).lower()] = int(match.group(2))
    return result


def discover_models(root: Path) -> Dict[str, ModelInfo]:
    models: Dict[str, ModelInfo] = {}
    base_settings = root / "models" / "mod_settings.f90"
    base_text = read_text(base_settings)
    base_params = _parse_integer_params(base_text)
    for directory in sorted((root / "models").glob("model*")):
        if not directory.is_dir():
            continue
        match = MODEL_RE.fullmatch(directory.name)
        if not match:
            continue
        model = match.group(1)
        settings = directory / "mod_model_settings.f90"
        text = read_text(settings)
        defaults = _parse_logicals(text)
        params = dict(base_params)
        params.update(_parse_integer_params(text))
        models[model] = ModelInfo(model, directory, settings, text, defaults, params, FAMILY_TOGGLES.get(model, ()))
    # Honour the model number declared in the source rather than the directory
    # name if they ever diverge.
    for model, info in list(models.items()):
        found = re.search(r"(?im)^\s*integer\s*,\s*parameter\s*::\s*jorek_model\s*=\s*(\d+)", info.text)
        if found and found.group(1).lstrip("0") != model.lstrip("0"):
            models[found.group(1)] = info
    return models


def parse_makefile_programs(root: Path) -> List[str]:
    text = read_text(root / "Makefile")
    match = re.search(r"(?ms)^most:\s*(.*?)(?=^\S|\Z)", text)
    if not match:
        return []
    body = match.group(1).replace("\\\n", " ")
    return re.findall(r"\b([A-Za-z_][A-Za-z0-9_]*)\b", body)


def discover_programs(root: Path, dirs: Sequence[str]) -> Dict[str, Path]:
    """Map executable stem -> source file for all PROGRAM sources in DIRS."""
    result: Dict[str, Path] = {}
    for directory in dirs:
        path = root / directory
        if not path.is_dir():
            continue
        for source in sorted(path.glob("*.f90")):
            text = read_text(source, "")
            match = PROGRAM_RE.search(text)
            if match:
                result.setdefault(match.group(1), source)
    return result


def parse_makefile_dirs(root: Path, model: str) -> List[str]:
    text = read_text(root / "Makefile")
    match = re.search(r"(?ms)^DIRS\s*:=\s*(.*?)(?=^[A-Za-z_$]|\Z)", text)
    if not match:
        return ["."]
    body = match.group(1).replace("\\\n", " ")
    body = body.replace("$(MODEL)", "model" + model)
    dirs = []
    for token in body.split():
        token = token.strip()
        if not token or token.startswith("#"):
            continue
        if "$(" in token or token.startswith("-"):
            continue
        if (root / token).is_dir():
            dirs.append(token)
    return dirs or ["."]


@dataclass
class FeatureSet:
    solver: str = "mumps"
    values: Dict[str, bool] = field(default_factory=lambda: dict(DEFAULT_FEATURES))
    debug: bool = False

    def enable(self, name: str, value: bool = True) -> None:
        if name not in self.values and name != "debug":
            raise BuildError("unknown feature: %s" % name)
        if name == "debug":
            self.debug = value
        else:
            self.values[name] = value

    def enabled(self, name: str) -> bool:
        return bool(self.values.get(name, False))

    def validate(self) -> None:
        if self.values.get("boost") and self.values.get("std_besselk"):
            raise BuildError("features 'boost' and 'std_besselk' are mutually exclusive")
        if self.values.get("bicgstab") and self.values.get("gmres"):
            raise BuildError("features 'bicgstab' and 'gmres' are mutually exclusive")
        if self.values.get("domm") and self.values.get("ext_field"):
            raise BuildError("features 'domm' and 'ext_field' are mutually exclusive")
        if self.values.get("no_tree") and self.values.get("quadtree"):
            raise BuildError("features 'no_tree' and 'quadtree' are mutually exclusive")
        if self.solver not in SOLVERS + ("all", "none"):
            raise BuildError("unknown solver: %s" % self.solver)
        if self.solver == "all":
            if self.values.get("pastix5") and self.values.get("pastix6"):
                raise BuildError("PaStiX 5 and PaStiX 6 cannot be selected together")
        if self.solver == "pastix5" and self.values.get("pastix6"):
            raise BuildError("PaStiX 5 and PaStiX 6 cannot be selected together")

    def feature_tokens(self) -> List[str]:
        tokens = []
        for name in sorted(self.values):
            if self.values[name]:
                tokens.append(name)
        if self.solver not in ("none",):
            tokens.append(self.solver)
            tokens.append("solver=" + self.solver)
        if self.debug:
            tokens.append("debug")
        return tokens

    def make_flags(self) -> List[str]:
        flags = []
        mapping = {
            "hdf5": "-DUSE_HDF5",
            "fftw": "-DUSE_FFTW",
            "boost": "-DUSE_BOOST",
            "std_besselk": "-DUSE_STD_BESSELK",
            "block": "-DUSE_BLOCK",
            "direct": "-DDIRECT_CONSTRUCTION",
            "no_tree": "-DUSE_NO_TREE",
            "quadtree": "-DUSE_QUADTREE",
            "complex_precond": "-DUSE_COMPLEX_PRECOND",
            "int64": "-DINTSIZE64",
            "taskloop": "-DUSE_TASKLOOP",
            "domm": "-DUSE_DOMM",
            "ext_field": "-DUSE_EXT_FIELD",
            "bicgstab": "-DUSE_BICGSTAB",
            "jec": "-DJECCD",
            "jec2diag": "-DJEC2DIAG",
            "imas": "-DUSE_IMAS",
            "catalyst": "-DUSE_CATALYST",
        }
        for name, flag in mapping.items():
            if self.values.get(name):
                flags.append(flag)
        return flags


@dataclass
class VariantSpec:
    name: str
    model: str
    features: FeatureSet
    params: Dict[str, int]
    toggles: Dict[str, bool]
    programs: Tuple[str, ...] = ("jorek2_main",)
    overrides: Dict[str, int] = field(default_factory=dict)
    source_root: Optional[Path] = None

    def param_tokens(self) -> List[str]:
        tokens = ["%s=%s" % (key, self.params[key]) for key in sorted(self.params)]
        for key in sorted(self.toggles):
            tokens.append("%s=%d" % (key, 1 if self.toggles[key] else 0))
        return tokens

    def build_key(self) -> str:
        import hashlib
        payload = "\n".join([
            "model=" + self.model,
            "solver=" + self.features.solver,
            "features=" + ",".join("%s=%d" % (k, 1 if v else 0) for k, v in sorted(self.features.values.items())),
            "debug=%d" % (1 if self.features.debug else 0),
            "params=" + ",".join("%s=%s" % (k, self.params[k]) for k in sorted(self.params)),
            "toggles=" + ",".join("%s=%d" % (k, 1 if self.toggles[k] else 0) for k in sorted(self.toggles)),
            "programs=" + ",".join(self.programs),
            "source_compatibility_revision=%d" % SOURCE_COMPATIBILITY_REVISION,
        ])
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def safe_name(self) -> str:
        base = "model" + self.model
        extras = []
        for key in ("with_TiTe", "with_vpar", "with_rho", "with_neutrals", "with_impurities"):
            if key in self.toggles:
                extras.append(key.replace("with_", "").lower() + ("1" if self.toggles[key] else "0"))
        for key in sorted(self.overrides):
            extras.append("%s%s" % (key, self.overrides[key]))
        extras.append(self.features.solver)
        if self.features.debug:
            extras.append("debug")
        name = base
        if extras:
            name += "-" + "-".join(extras)
        return name


def make_variant(
    model: str,
    models: Dict[str, ModelInfo],
    features: FeatureSet,
    params: Optional[Dict[str, int]] = None,
    toggles: Optional[Dict[str, bool]] = None,
    programs: Sequence[str] = ("jorek2_main",),
) -> VariantSpec:
    if model not in models:
        raise BuildError("unknown JOREK model: %s" % model)
    effective = replace(features, values=dict(features.values))
    # The stellarator equilibrium path in models 180/183 still calls the
    # R-tree API even when USE_QUADTREE is selected.  That upstream mismatch
    # makes the quadtree variant unlinkable; use the R-tree path instead.
    if model in ("180", "183"):
        effective.values["quadtree"] = False
        effective.values["no_tree"] = False
    info = models[model]
    merged_params = {k: v for k, v in info.params.items() if k in HARDCODED_PARAMS}
    if params:
        for key, value in params.items():
            if key not in HARDCODED_PARAMS:
                raise BuildError("unknown hard-coded parameter %s (known: %s)" % (key, ", ".join(HARDCODED_PARAMS)))
            merged_params[key] = int(value)
    merged_toggles = {key: bool(info.defaults.get(key.lower(), False)) for key in info.toggles}
    if toggles:
        for key, value in toggles.items():
            if key not in merged_toggles:
                raise BuildError("model %s has no extension '%s' (available: %s)" % (model, key, ", ".join(info.toggles)))
            merged_toggles[key] = bool(value)
    if features.enabled("imas") and features.enabled("catalyst"):
        pass
    spec = VariantSpec(
        name="",
        model=model,
        features=effective,
        params=merged_params,
        toggles=merged_toggles,
        programs=tuple(programs),
        overrides={k: int(v) for k, v in (params or {}).items() if info.params.get(k) != int(v)},
    )
    spec.name = spec.safe_name()
    return spec


def complete_variants(
    models: Dict[str, ModelInfo],
    features: FeatureSet,
    programs: Sequence[str] = ("jorek2_main",),
    include_families: bool = True,
) -> List[VariantSpec]:
    variants: List[VariantSpec] = []
    for model in sorted(models):
        info = models[model]
        if include_families and info.toggles:
            # with_refluid is declared but explicitly unsupported by the model;
            # do not generate builds that the source itself rejects.
            toggles = [t for t in info.toggles if t.lower() != "with_refluid"]
            for values in itertools.product((False, True), repeat=len(toggles)):
                mapping = dict(zip(toggles, values))
                spec = make_variant(model, models, replace(features), toggles=mapping, programs=programs)
                spec.name = spec.safe_name()
                variants.append(spec)
        else:
            variants.append(make_variant(model, models, replace(features), programs=programs))
    return variants


# ---------------------------------------------------------------------------
# Source staging and parameter rewriting
# ---------------------------------------------------------------------------
def _replace_declaration(text: str, name: str, value: str) -> Tuple[str, bool]:
    pattern = re.compile(
        r"(?im)^(\s*(?:integer|logical|real|character)[^\n:]*::\s*" + re.escape(name) + r"\s*=\s*)([^!\n]+?)(\s*(?:!.*)?)$"
    )
    found = False

    def repl(match: re.Match) -> str:
        nonlocal found
        found = True
        old = match.group(2).strip()
        return match.group(1) + value + match.group(3)

    new = pattern.sub(repl, text)
    return new, found


def patch_settings(source: Path, spec: VariantSpec) -> None:
    settings = source / "models" / "mod_settings.f90"
    text = read_text(settings)
    for key, value in spec.params.items():
        if key in ("n_tor", "n_coord_tor", "l_pol_domm", "n_period", "n_coord_period",
                   "n_plane", "n_order", "n_nodes_max", "n_elements_max", "n_boundary_max",
                   "n_pieces_max"):
            text, ok = _replace_declaration(text, key, str(value))
            if not ok:
                raise BuildError("could not set %s in models/mod_settings.f90" % key)
    if int(spec.params.get("n_order", 3)) % 2 == 0:
        raise BuildError("n_order must be odd (got %s)" % spec.params.get("n_order"))
    n_tor = int(spec.params.get("n_tor", 1))
    n_plane = int(spec.params.get("n_plane", 1))
    if n_plane < 2 * (n_tor - 1):
        raise BuildError("n_plane=%d is too small for n_tor=%d (need n_plane >= %d)" % (n_plane, n_tor, 2 * (n_tor - 1)))
    write_text(settings, text)

    model_settings = source / "models" / ("model" + spec.model) / "mod_model_settings.f90"
    model_text = read_text(model_settings)
    for key, value in spec.toggles.items():
        model_text, ok = _replace_declaration(model_text, key, ".true." if value else ".false.")
        if not ok:
            raise BuildError("could not set %s in %s" % (key, model_settings))
    write_text(model_settings, model_text)


def _apply_coronal_debug_denormal_fix(source: Path, spec: VariantSpec) -> None:
    """Avoid trapping valid subnormal values in impurity coronal-equilibrium setup.

    Very small charge-state populations can legitimately enter the subnormal
    range during ADAS interpolation. Gfortran's denormal-operand trap then
    aborts an otherwise valid debug run before the solver starts. Keep the
    invalid, divide-by-zero, and overflow traps enabled.
    """
    if not spec.features.debug or not spec.toggles.get("with_impurities", False):
        return

    path = source / "defaults.mk"
    if not path.is_file():
        return

    text = read_text(path)
    marker = "# JOREK_SUITE_CORONAL_DEBUG_DENORMAL_FIX_V1"
    if marker in text:
        return

    pattern = re.compile(
        r"(?m)^([ \t]*FLAGS[ \t]*\+=[ \t]*)"
        r"-ffpe-trap=invalid,zero,overflow,denormal([ \t]*(?:#.*)?)$"
    )
    matches = list(pattern.finditer(text))
    if len(matches) == 0:
        if "-ffpe-trap" in text and "denormal" in text:
            raise BuildError(
                "cannot apply impurity debug floating-point fix: "
                "defaults.mk uses an unrecognised denormal-trap setting"
            )
        return
    if len(matches) != 1:
        raise BuildError(
            "cannot apply impurity debug floating-point fix: "
            "expected one GNU denormal-trap setting in defaults.mk"
        )

    match = matches[0]
    indent_match = re.match(r"[ \t]*", match.group(1))
    indent = indent_match.group(0) if indent_match else ""
    replacement = (
        match.group(1)
        + "-ffpe-trap=invalid,zero,overflow"
        + match.group(2)
        + "\n"
        + indent
        + marker
    )
    text = text[:match.start()] + replacement + text[match.end():]
    write_text(path, text)

def _apply_source_compatibility_fixes(source: Path, spec: VariantSpec) -> None:
    """Apply narrowly scoped fixes for known upstream model-source defects.

    These are not feature switches: they remove duplicate declarations that a
    strict modern compiler rejects.  Each fix is tied to a model and is logged
    in docs/VARIANTS.md.
    """
    if spec.model == "001":
        path = source / "models" / "model001" / "mod_elt_matrix.f90"
        text = read_text(path)
        duplicate = "type (type_node),optional :: aux_nodes(n_vertex_max)\n"
        if duplicate in text:
            text = text.replace(duplicate, "", 1)
            write_text(path, text)
    if spec.features.solver in ("pastix6", "pastix5", "all"):
        path = source / "solvers" / "ptx.cpp"
        text = read_text(path)
        if "#include <mkl_spblas.h>" in text:
            text = text.replace("#include <mkl_spblas.h>\n#include <mkl.h>\n", "")
        if spec.features.solver in ("pastix6", "all") and "#include <mpi.h>" not in text:
            # ptx.cpp calls MPI_Fint/MPI_Comm and MPI routines directly.
            # Do not rely on PaStiX/SPM headers to re-export mpi.h.
            include_anchor = "#include <string>\n"
            if include_anchor not in text:
                raise BuildError(
                    "cannot apply PaStiX 6 MPI-header fix: solvers/ptx.cpp "
                    "has no stable standard-header insertion point")
            text = text.replace(
                include_anchor, include_anchor + "#include <mpi.h>\n", 1)
        # PaStiX 6.3 added the leading dimension to task_solve.
        text = text.replace(
            "pastix_task_solve(pastix_data, nrhs, x, spm->n);",
            "pastix_task_solve(pastix_data, spm->n, nrhs, x, spm->n);")
        write_text(path, text)
    if spec.features.solver in ("pastix5", "all"):
        path = source / "solvers" / "mod_pastix.f90"
        text = read_text(path)
        old = '#elif USE_PASTIX\n#include "pastix_fortran.h"\n\n  use mod_integer_types\n'
        new = '#elif USE_PASTIX\n  use mod_integer_types\n#include "pastix_fortran.h"\n'
        if old in text:
            write_text(path, text.replace(old, new, 1))
    if spec.features.solver in ("strumpack", "all"):
        path = source / "solvers" / "spk.cpp"
        text = read_text(path)
        if "#include <sys/sysinfo.h>" in text:
            write_text(path, text.replace(
                "#include <sys/sysinfo.h>",
                "#ifndef __APPLE__\n#include <sys/sysinfo.h>\n#endif"))
    if spec.model == "712":
        path = source / "models" / "model712" / "initialise_parameters.f90"
        text = read_text(path)
        if "eta_ARAZ_on == .true." in text:
            write_text(path, text.replace("eta_ARAZ_on == .true.", "eta_ARAZ_on .eqv. .true."))
    if spec.model in ("401", "502", "711", "712"):
        replacements = {
            "diagnostics/integrals.f90": ("""#else
        call sources(xpoint, xcase, y_g(ms,mt), Z_xpoint, eq_g(var_psi,ms,mt), psi_axis, &
          psi_limit, part_src, heat_src)
#endif""", """#elif (JOREK_MODEL == 401) || (JOREK_MODEL == 502) || (JOREK_MODEL == 711) || (JOREK_MODEL == 712)
        call sources(xpoint, xcase, y_g(ms,mt), Z_xpoint, eq_g(var_psi,ms,mt), psi_axis, &
          psi_limit, part_src, heat_src_i, heat_src_e)
        heat_src = heat_src_i + heat_src_e
#else
        call sources(xpoint, xcase, y_g(ms,mt), Z_xpoint, eq_g(var_psi,ms,mt), psi_axis, &
          psi_limit, part_src, heat_src)
#endif"""),
            "diagnostics/mod_integrals3D.f90": ("""#else
        call sources(xpoint, xcase, y_g(mp,ms,mt), Z_xpoint, psi_as_coord, psi_axis, psi_bnd, &
                     particle_source,heat_source)
#endif""", """#elif (JOREK_MODEL == 401) || (JOREK_MODEL == 502) || (JOREK_MODEL == 711) || (JOREK_MODEL == 712)
        call sources(xpoint, xcase, y_g(mp,ms,mt), Z_xpoint, psi_as_coord, psi_axis, psi_bnd, &
                     particle_source,heat_source_i,heat_source_e)
        heat_source = heat_source_i + heat_source_e
#else
        call sources(xpoint, xcase, y_g(mp,ms,mt), Z_xpoint, psi_as_coord, psi_axis, psi_bnd, &
                     particle_source,heat_source)
#endif"""),
            "diagnostics/integrals_3D.f90": ("""#else
        call sources(xpoint, xcase, y_g(ms,mt), ES%Z_xpoint, ps0, ES%psi_axis, psi_limit, &
                     particle_source,heat_source)
#endif""", """#elif (JOREK_MODEL == 401) || (JOREK_MODEL == 502) || (JOREK_MODEL == 711) || (JOREK_MODEL == 712)
        call sources(xpoint, xcase, y_g(ms,mt), ES%Z_xpoint, ps0, ES%psi_axis, psi_limit, &
                     particle_source,heat_source_i,heat_source_e)
        heat_source = heat_source_i + heat_source_e
#else
        call sources(xpoint, xcase, y_g(ms,mt), ES%Z_xpoint, ps0, ES%psi_axis, psi_limit, &
                     particle_source,heat_source)
#endif"""),
        }
        for relative, (old, replacement) in replacements.items():
            path = source / relative
            text = read_text(path)
            if old in text:
                write_text(path, text.replace(old, replacement, 1))
    if spec.model == "333":
        path = source / "models" / "model333" / "construct_variables.f90"
        text = read_text(path)
        # Fortran is case-insensitive: the dummy VAR_t collides with the
        # model parameter var_T imported from mod_parameters.  Rename the
        # dummy argument consistently; all calls are positional.
        if "VAR_t" in text:
            write_text(path, text.replace("VAR_t", "VAR_t_d"))
    _apply_xpoint_intersection_guards(source)
    _apply_core_flux_crossing_fix(source)
    _apply_axis_jacobian_safety_fix(source)
    _apply_inside_wall_row_alignment_fix(source)
    _apply_coronal_debug_denormal_fix(source, spec)
    if spec.model == "306":
        path = source / "matrix" / "construct_matrix_mod.f90"
        text = read_text(path)
        text = text.replace(
            "        thread_struct(omp_tid)%delta_s, thread_struct(omp_tid)%delta_t, i_tor_min, i_tor_max,      &\n        aux_nodes, thread_struct(omp_tid)%ELM_pnn)",
            "        thread_struct(omp_tid)%delta_s, thread_struct(omp_tid)%delta_t, i_tor_min, i_tor_max,      &\n        thread_struct(omp_tid)%ELM_pnn)")
        text = text.replace(
            "        i_tor_min, i_tor_max, aux_nodes)\n    endif",
            "        i_tor_min, i_tor_max)\n    endif")
        write_text(path, text)
    if spec.model in ("305", "306"):
        path = source / "models" / ("model" + spec.model) / "initial_conditions.f90"
        text = read_text(path)
        if ":: Omega" not in text.split("contains")[0]:
            marker = "real*8     :: amplitude, psi, psi_n, theta\n"
            declaration = ("real*8     :: Omega, dOmega_dpsi, dOmega_dz, dOmega_dpsi2, "
                           "dOmega_dz2, dOmega_dpsi_dz\n")
            if marker in text:
                text = text.replace(marker, marker + declaration, 1)
                write_text(path, text)



def _apply_core_flux_crossing_fix(source: Path) -> None:
    """Select the nearest valid intersection for closed core flux surfaces.

    The legacy find_crossing routine returned the first successful surface
    piece in storage order.  For a ray from the magnetic axis, that is not
    necessarily the first physical intersection.  The dedicated strict
    routine scans every piece, rejects extrapolated roots, and selects the
    crossing nearest the axis along the radial coordinate line.

    The X-point grid uses this strict path only for closed core surfaces.
    Other open-field-line and divertor paths retain the legacy behaviour.
    """
    crossing_path = source / "grids" / "grid_utils" / "find_crossing.f90"
    if not crossing_path.is_file():
        return

    crossing_text = read_text(crossing_path)
    marker = "JOREK_SUITE_CORE_CROSSING_SELECTION_V1"
    if marker not in crossing_text:
        if "call find_crossing_on_surface_piece" not in crossing_text:
            raise BuildError(
                "cannot apply core-crossing fix: find_crossing.f90 does not "
                "contain the expected surface-piece solver"
            )
        nearest_routine = r"""
! JOREK_SUITE_CORE_CROSSING_SELECTION_V1
!
! For a core flux surface, a radial coordinate line starts at the magnetic
! axis (t_tht=-1) and proceeds outwards (t_tht=+1).  A ray can intersect a
! non-star-shaped or numerically distorted contour more than once.  Do not
! return the first contour piece in storage order: choose the intersection
! nearest the axis, and reject extrapolated or unconverged intersections.
subroutine find_crossing_nearest(node_list,element_list,surface_list,j_surf,R_c,Z_c, &
                                 R_out,Z_out,ielm_flux,r_flux,s_flux,t_tht,ifail,gofast)

  use data_structure
  use mod_interp, only: interp_RZ
  implicit none

  type (type_node_list),    intent(in)    :: node_list
  type (type_element_list), intent(in)    :: element_list
  type (type_surface_list), intent(in)    :: surface_list
  integer,                  intent(in)    :: j_surf
  real*8,                   intent(inout) :: R_c(4), Z_c(4)
  real*8,                   intent(inout) :: R_out, Z_out
  integer,                  intent(inout) :: ielm_flux
  real*8,                   intent(inout) :: r_flux, s_flux, t_tht
  integer,                  intent(inout) :: ifail
  logical,                  intent(in)    :: gofast

  integer :: k, ifail_candidate, best_element, candidate_element
  real*8  :: candidate_R_coord, candidate_Z_coord, candidate_r, candidate_s, candidate_t
  real*8  :: surface_R, surface_Z, line_R, line_Z, dummy, residual, best_t
  logical :: found

  real*8, parameter :: segment_tol = 1.d-5
  real*8, parameter :: crossing_tol = 1.d-6

  found = .false.
  best_t = 1.d99
  best_element = 0
  ifail = 99
  ielm_flux = 0

  if ((R_c(1) .eq. R_c(3)) .and. (Z_c(1) .eq. Z_c(3))) then
    ifail = 9
    return
  endif

  do k=1,surface_list%flux_surfaces(j_surf)%n_pieces

    ifail_candidate = 99
    candidate_R_coord = 0.d0
    candidate_Z_coord = 0.d0
    candidate_r = 0.d0
    candidate_s = 0.d0
    candidate_t = 0.d0

    call find_crossing_on_surface_piece(node_list,element_list,surface_list%flux_surfaces(j_surf), &
                                        k, R_c,Z_c, candidate_R_coord,candidate_Z_coord, &
                                        candidate_r,candidate_s,candidate_t,ifail_candidate,gofast)

    if (ifail_candidate .ne. 0) cycle

    ! r_flux/s_flux are local element coordinates. Reject extrapolated roots.
    if (candidate_r .lt. -segment_tol .or. candidate_r .gt. 1.d0+segment_tol) cycle
    if (candidate_s .lt. -segment_tol .or. candidate_s .gt. 1.d0+segment_tol) cycle

    ! t_tht parameterises the axis-to-separatrix radial curve.
    if (candidate_t .lt. -1.d0-segment_tol .or. candidate_t .gt. 1.d0+segment_tol) cycle

    ! The legacy piece solver can also report success when the Newton step is
    ! small even if the two curves have not actually converged. Re-evaluate
    ! both curves at the returned parameters and require the same physical
    ! residual tolerance used by its endpoint test.
    candidate_element = surface_list%flux_surfaces(j_surf)%elm(k)
    call interp_RZ(node_list,element_list,candidate_element,candidate_r,candidate_s,surface_R,surface_Z)
    call CUB1D(R_c(1),R_c(2),R_c(3),R_c(4),candidate_t,line_R,dummy)
    call CUB1D(Z_c(1),Z_c(2),Z_c(3),Z_c(4),candidate_t,line_Z,dummy)
    residual = sqrt((surface_R-line_R)**2 + (surface_Z-line_Z)**2)
    if (residual .gt. crossing_tol) cycle

    ! The first endpoint of polar segment 1 is the magnetic axis (t_tht=-1).
    if (candidate_t .lt. best_t) then
      best_t = candidate_t
      best_element = candidate_element
      R_out = candidate_R_coord
      Z_out = candidate_Z_coord
      r_flux = candidate_r
      s_flux = candidate_s
      t_tht = candidate_t
      found = .true.
    endif

  enddo

  if (found) then
    ielm_flux = best_element
    ifail = 0
  else
    ielm_flux = 0
    ifail = 99
  endif

  return
end subroutine find_crossing_nearest
"""
        crossing_text = crossing_text.rstrip() + "\n\n" + nearest_routine.strip() + "\n"
        write_text(crossing_path, crossing_text)

    grid_path = source / "grids" / "grid_xpoint.f90"
    if not grid_path.is_file():
        return

    grid_text = read_text(grid_path)
    grid_marker = "! JOREK_SUITE_CORE_FLUX_CROSSING_V1"
    if grid_marker in grid_text:
        return

    declaration_old = (
        "integer             :: i, j, k, l, m, n_psi, n_flux_2, n_open_2, n_tht_2, n_psi_2, i2, j2\n"
    )
    declaration_new = (
        "integer             :: i, j, k, l, m, n_psi, n_flux_2, n_open_2, n_tht_2, n_psi_2, i2, j2, n_piece_try\n"
    )

    loop_old = """do i=1,n_flux_2+n_open_2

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

enddo"""
    loop_new = """! JOREK_SUITE_CORE_FLUX_CROSSING_V1
do i=1,n_flux_2+n_open_2

  do j=1, n_tht_2

    ! Closed core surfaces must intersect the axis-to-separatrix segment.
    ! Do not silently fall through to an outer polar segment if that crossing
    ! cannot be found: doing so can connect a core node to the opposite side.
    n_piece_try = n_pieces
    if (i .le. n_flux_2) n_piece_try = 1

    do k=1,n_piece_try

      R_cub1d = (/ R_polar(k,1,j), 3.d0/2.d0 *(R_polar(k,2,j)-R_polar(k,1,j)), &
                   R_polar(k,4,j), 3.d0/2.d0 *(R_polar(k,4,j)-R_polar(k,3,j))  /)
      Z_cub1d = (/ Z_polar(k,1,j), 3.d0/2.d0 *(Z_polar(k,2,j)-Z_polar(k,1,j)), &
                   Z_polar(k,4,j), 3.d0/2.d0 *(Z_polar(k,4,j)-Z_polar(k,3,j)) /)

      if (i .le. n_flux_2) then
        call find_crossing_nearest(node_list,element_list,flux_list,i,R_cub1d,Z_cub1d, &
                       RR_new(i+1,j),ZZ_new(i+1,j),ielm_flux(i+1,j),s_flux(i+1,j),t_flux(i+1,j),t_tht(i+1,j),ifail,.false.)
      else
        call find_crossing(node_list,element_list,flux_list,i,R_cub1d,Z_cub1d, &
                       RR_new(i+1,j),ZZ_new(i+1,j),ielm_flux(i+1,j),s_flux(i+1,j),t_flux(i+1,j),t_tht(i+1,j),ifail,.false.)
      endif

      if (ifail .eq. 0) then
        call interp(node_list,element_list,ielm_flux(i+1,j),1,1,s_flux(i+1,j),t_flux(i+1,j),&
                    PSg1,dPSg1_dr,dPSg1_ds,dPSg1_drs,dPSg1_drr,dPSg1_dss)

        k_cross(i+1,j) = k
        exit
      endif

    enddo

    if (ifail .ne. 0) then
      if (i .le. n_flux_2) then
        write(*,*) ' ERROR in grid_xpoint: no valid core flux-surface crossing: ',i,j,ifail
        stop
      else
        write(*,*) ' WARNING (1) node not found (1) : ',ifail,i,j
      endif
    endif

  enddo

enddo"""
    if declaration_old not in grid_text or grid_text.count(declaration_old) != 1:
        raise BuildError(
            "cannot apply core-crossing fix: grids/grid_xpoint.f90 declaration block changed"
        )
    if loop_old not in grid_text or grid_text.count(loop_old) != 1:
        raise BuildError(
            "cannot apply core-crossing fix: grids/grid_xpoint.f90 core crossing loop changed"
        )

    grid_text = grid_text.replace(declaration_old, declaration_new, 1)
    grid_text = grid_text.replace(loop_old, loop_new, 1)
    write_text(grid_path, grid_text)




def _apply_axis_jacobian_safety_fix(source: Path) -> None:
    """Recognise the collapsed axis and reject saddle points as magnetic axes.

    On a flux-aligned grid, all nodes on the magnetic axis are explicitly
    marked and geometrically collapsed to one point.  Use that construction
    directly instead of running a gradient search on the singular axis ring.
    On non-collapsed grids, accept a Newton stationary point only when its
    Hessian is definite; a saddle point is not a magnetic axis.
    """
    axis_path = source / "diagnostics" / "find_axis.f90"
    if axis_path.is_file():
        text = read_text(axis_path)
        marker = "JOREK_SUITE_AXIS_NODE_AND_EXTREMUM_CHECK_V1"
        if marker not in text:
            declaration_old = "real*8  :: x(2), s, t, xerr, ferr, s_axis_init, t_axis_init\n"
            declaration_new = (
                declaration_old
                + "real*8  :: axis_node_R, axis_node_Z, axis_node_psi, axis_tol, psi_tol\n"
                + "real*8  :: det_hessian, hessian_scale, coord_jacobian, grad_tol\n"
                + "integer :: axis_node_count, axis_node_ref\n"
            )
            logical_old = "logical :: found_axis, axis_in_rst_file, restarting_now, GS_equil_phase\n"
            logical_new = logical_old + "logical :: axis_nodes_coincident\n"
            if text.count(declaration_old) != 1 or text.count(logical_old) != 1:
                raise BuildError(
                    "cannot apply axis-node fix: diagnostics/find_axis.f90 local declarations changed"
                )
            text = text.replace(declaration_old, declaration_new, 1)
            text = text.replace(logical_old, logical_new, 1)

            init_anchor = (
                "ifail        = 1\n"
                "ij_axis      = 1 \n"
                "psi_axis     = 1.d20\n"
            )
            axis_node_block = r"""
! JOREK_SUITE_AXIS_NODE_AND_EXTREMUM_CHECK_V1
! A flux-aligned grid represents the magnetic axis by coincident axis_node
! vertices.  The coordinate map is singular at that collapsed ring, so a
! Newton search in element coordinates can converge to a nearby saddle.
axis_node_ref = 0
axis_node_count = 0
axis_nodes_coincident = .true.
axis_node_R = 0.d0
axis_node_Z = 0.d0
axis_node_psi = 0.d0
axis_tol = 1.d-10
psi_tol = 1.d-12

do i=1,node_list%n_nodes
  if (.not. node_list%node(i)%axis_node) cycle
  if (.not. allocated(node_list%node(i)%values)) then
    axis_nodes_coincident = .false.
    exit
  endif

  axis_node_count = axis_node_count + 1
  if (axis_node_ref .eq. 0) then
    axis_node_ref = i
    axis_node_R = node_list%node(i)%x(1,1,1)
    axis_node_Z = node_list%node(i)%x(1,1,2)
    axis_node_psi = node_list%node(i)%values(1,1,1)
    axis_tol = 1.d-10 * max(1.d0,abs(axis_node_R),abs(axis_node_Z))
    psi_tol = 1.d-12 * max(1.d0,abs(axis_node_psi))
  else
    if (abs(node_list%node(i)%x(1,1,1)-axis_node_R) .gt. axis_tol) axis_nodes_coincident = .false.
    if (abs(node_list%node(i)%x(1,1,2)-axis_node_Z) .gt. axis_tol) axis_nodes_coincident = .false.
    if (abs(node_list%node(i)%values(1,1,1)-axis_node_psi) .gt. psi_tol) axis_nodes_coincident = .false.
  endif
enddo

if ((axis_node_count .ge. 4) .and. axis_nodes_coincident) then
  do i=1,element_list%n_elements
    do iv=1,4
      if (element_list%element(i)%vertex(iv) .ne. axis_node_ref) cycle

      i_elm_axis = i
      select case (iv)
      case (1)
        s_axis = 0.d0
        t_axis = 0.d0
      case (2)
        s_axis = 1.d0
        t_axis = 0.d0
      case (3)
        s_axis = 1.d0
        t_axis = 1.d0
      case (4)
        s_axis = 0.d0
        t_axis = 1.d0
      end select

      R_axis = axis_node_R
      Z_axis = axis_node_Z
      psi_axis = axis_node_psi
      ifail = 0
      if (my_id .eq. 0) write(*,'(A,i6,3f14.8)') &
        ' magnetic axis (collapsed axis nodes) : ',i_elm_axis,R_axis,Z_axis,psi_axis
      deallocate(include_pt, grad_psi)
      return
    enddo
  enddo
endif
"""
            if init_anchor not in text or text.count(init_anchor) != 1:
                raise BuildError(
                    "cannot apply axis-node fix: diagnostics/find_axis.f90 initialisation block changed"
                )
            text = text.replace(init_anchor, init_anchor + axis_node_block, 1)

            candidate_old = """  if (ifail .ne. 0 ) then      ! --- if Newton's method failed, exclude element in next search
    include_pt(i_elm_axis,:,:) = .false.
  else
    found_axis = .true.
    s_axis     = s
    t_axis     = t
    exit
  endif"""
            candidate_new = """  if (ifail .ne. 0 ) then      ! --- If Newton's method failed, exclude element in next search
    include_pt(i_elm_axis,:,:) = .false.
  else
    ! A stationary saddle is an X-point, not a magnetic axis.  At a true
    ! extremum the Hessian determinant in (s,t) is positive; its sign is
    ! invariant under a nonsingular coordinate transformation.
    call interp(node_list,element_list,i_elm_axis,1,1,s,t,P,P_s,P_t,P_st,P_ss,P_tt)
    call interp_RZ(node_list,element_list,i_elm_axis,s,t,R,R_s,R_t,Z,Z_s,Z_t)
    coord_jacobian = R_s*Z_t - R_t*Z_s
    det_hessian = P_ss*P_tt - P_st*P_st
    hessian_scale = max(abs(P_ss*P_tt),P_st*P_st)
    grad_tol = 1.d-12 * max(1.d0,abs(P))

    if ((abs(P_s)+abs(P_t) .le. grad_tol) .and. (abs(coord_jacobian) .gt. 1.d-20) .and. &
        (hessian_scale .gt. tiny(1.d0)) .and. &
        (det_hessian .gt. 100.d0*epsilon(1.d0)*hessian_scale)) then
      found_axis = .true.
      s_axis     = s
      t_axis     = t
      exit
    else
      ! Exclude this Gaussian starting point only: another point in the same
      ! element may converge to the actual extremum.
      include_pt(i_elm_axis,min_indices(2),min_indices(3)) = .false.
      ifail = 1
    endif
  endif"""
            if candidate_old not in text or text.count(candidate_old) != 1:
                raise BuildError(
                    "cannot apply extremum check: diagnostics/find_axis.f90 Newton result block changed"
                )
            text = text.replace(candidate_old, candidate_new, 1)

            fallback_old = """if (.not. found_axis) then    ! --- if all the attempts to find axis failed, the axis is the initial solution
  s_axis     = s_axis_init
  t_axis     = t_axis_init
  i_elm_axis = i_elm_axis_init
endif"""
            fallback_new = """if (.not. found_axis) then    ! --- if all the attempts to find axis failed, the axis is the initial solution
  s_axis     = s_axis_init
  t_axis     = t_axis_init
  i_elm_axis = i_elm_axis_init
  ifail      = 1
endif"""
            if fallback_old not in text or text.count(fallback_old) != 1:
                raise BuildError(
                    "cannot apply extremum check: diagnostics/find_axis.f90 fallback block changed"
                )
            text = text.replace(fallback_old, fallback_new, 1)
            write_text(axis_path, text)

    grid_path = source / "grids" / "grid_xpoint.f90"
    if grid_path.is_file():
        text = read_text(grid_path)
        marker = "! JOREK_SUITE_AXIS_CALL_STATUS_V1"
        if marker not in text:
            declaration_old = (
                "integer             :: i_elm_axis, i_elm_xpoint(2), i_elm_find(8), i_sep, i_max, i_find, npl, ifail\n"
            )
            declaration_new = (
                "integer             :: i_elm_axis, i_elm_xpoint(2), i_elm_find(8), i_sep, i_max, i_find, npl, ifail\n"
                "integer             :: ifail_axis, ifail_xpoint\n"
            )
            if declaration_old not in text or text.count(declaration_old) != 1:
                raise BuildError(
                    "cannot apply axis-call status fix: grids/grid_xpoint.f90 error-code declaration changed"
                )

            call_old = (
                "call find_axis(my_id,node_list,element_list,psi_axis,R_axis,Z_axis,i_elm_axis,s_axis,t_axis,ifail)\n"
                "\n"
                "call find_xpoint(my_id,node_list,element_list,psi_xpoint,R_xpoint,Z_xpoint,i_elm_xpoint,s_xpoint,t_xpoint,xcase,ifail)"
            )
            call_start_new = """! JOREK_SUITE_AXIS_CALL_STATUS_V1
call find_axis(my_id,node_list,element_list,psi_axis,R_axis,Z_axis,i_elm_axis,s_axis,t_axis,ifail_axis)
if (ifail_axis .ne. 0) then
  write(*,*) ' WARNING in grid_xpoint: initial magnetic-axis search did not converge'
  write(*,*) '          fallback will be checked after grid construction'
endif
call find_xpoint(my_id,node_list,element_list,psi_xpoint,R_xpoint,Z_xpoint,i_elm_xpoint,s_xpoint,t_xpoint,xcase,ifail_xpoint)"""
            call_end_new = """! JOREK_SUITE_AXIS_CALL_STATUS_V1
call find_axis(my_id,node_list,element_list,psi_axis,R_axis,Z_axis,i_elm_axis,s_axis,t_axis,ifail_axis)
if (ifail_axis .ne. 0) then
  write(*,*) ' ERROR in grid_xpoint: final grid has no verified collapsed magnetic axis'
  stop
endif
call find_xpoint(my_id,node_list,element_list,psi_xpoint,R_xpoint,Z_xpoint,i_elm_xpoint,s_xpoint,t_xpoint,xcase,ifail_xpoint)"""

            if declaration_old not in text or text.count(call_old) != 2:
                raise BuildError(
                    "cannot apply axis-call status fix: grids/grid_xpoint.f90 axis/X-point call pairs changed"
                )
            text = text.replace(declaration_old, declaration_new, 1)
            text = text.replace(call_old, call_start_new, 1)
            text = text.replace(call_old, call_end_new, 1)
            write_text(grid_path, text)

    check_path = source / "grids" / "grid_utils" / "check_grid.f90"
    if check_path.is_file():
        text = read_text(check_path)
        marker = "JOREK_SUITE_JACOBIAN_ORIENTATION_CONSISTENCY_V2"
        if marker not in text:
            declaration_old = "integer             :: ielm, ivert, idof, ms, mt\n"
            declaration_new = declaration_old + "integer             :: grid_orientation, element_orientation\n"
            if text.count(declaration_old) != 1:
                raise BuildError(
                    "cannot apply Jacobian-orientation fix: check_grid.f90 local declarations changed"
                )
            if "integer             :: grid_orientation, element_orientation" not in text:
                text = text.replace(declaration_old, declaration_new, 1)

            init_old = "problem_found = .false.\n"
            init_new = init_old + "grid_orientation = 0\n"
            if text.count(init_old) != 1:
                raise BuildError(
                    "cannot apply Jacobian-orientation fix: check_grid.f90 initialisation changed"
                )
            if "grid_orientation = 0" not in text:
                text = text.replace(init_old, init_new, 1)

            legacy = """  ! JOREK_SUITE_NONPOSITIVE_JACOBIAN_CHECK_V1
  ! The generated grid has positive orientation; an element with an
  ! everywhere-negative Jacobian is inverted even if no sign change occurs.
  if ( xjac_min .le. 0.d0 ) then
    write(*,*) 'ERROR in check_grid: Jacobian is non-positive or changes sign inside element!'
    write(*,'(1x,a,i7,a,f9.4,a,f9.4)') 'Element ', ielm, ' near R=',x_g, ' Z=', y_g
    write(*,*) xjac_min, xjac_max
    problem_found = .true.
  end if"""
            original = """  if ( xjac_min * xjac_max < 0.d0 ) then
    write(*,*) 'ERROR in check_grid: Jacobian changes sign inside element!'
    write(*,'(1x,a,i7,a,f9.4,a,f9.4)') 'Element ', ielm, ' near R=',x_g, ' Z=', y_g
    write(*,*) xjac_min, xjac_max
    problem_found = .true.
  end if"""
            replacement = """  ! JOREK_SUITE_JACOBIAN_ORIENTATION_CONSISTENCY_V2
  ! Either global orientation is acceptable, but every element must have a
  ! nonzero Jacobian with the same orientation as the rest of the mesh.
  if ( xjac_min * xjac_max < 0.d0 ) then
    write(*,*) 'ERROR in check_grid: Jacobian changes sign inside element!'
    write(*,'(1x,a,i7,a,f9.4,a,f9.4)') 'Element ', ielm, ' near R=',x_g, ' Z=', y_g
    write(*,*) xjac_min, xjac_max
    problem_found = .true.
  elseif (xjac_min .le. 0.d0 .and. xjac_max .ge. 0.d0) then
    write(*,*) 'ERROR in check_grid: Jacobian vanishes inside element!'
    write(*,'(1x,a,i7,a,f9.4,a,f9.4)') 'Element ', ielm, ' near R=',x_g, ' Z=', y_g
    write(*,*) xjac_min, xjac_max
    problem_found = .true.
  else
    element_orientation = 1
    if (xjac_max .lt. 0.d0) element_orientation = -1

    if (grid_orientation .eq. 0) then
      grid_orientation = element_orientation
    elseif (element_orientation .ne. grid_orientation) then
      write(*,*) 'ERROR in check_grid: element orientation differs from the rest of the mesh!'
      write(*,'(1x,a,i7,a,f9.4,a,f9.4)') 'Element ', ielm, ' near R=',x_g, ' Z=', y_g
      write(*,*) xjac_min, xjac_max
      problem_found = .true.
    endif
  endif"""
            if legacy in text:
                text = text.replace(legacy, replacement, 1)
            elif original in text:
                text = text.replace(original, replacement, 1)
            else:
                raise BuildError(
                    "cannot apply Jacobian-orientation fix: check_grid.f90 Jacobian condition changed"
                )
            write_text(check_path, text)


def _apply_inside_wall_row_alignment_fix(source: Path) -> None:
    """Keep wall-grid row connections inside the available node ranges.

    In create_grid_inside_wall_usual, i_start is an offset into the adjacent
    row. The original code could retain more points in the current row than
    the adjacent row had available after that offset, creating invalid
    node_index entries and eventually dereferencing an uninitialised
    elm_node_index entry during grid conversion.
    """
    path = source / "grids" / "grid_inside_wall.f90"
    if not path.is_file():
        return

    text = read_text(path)
    marker = "! JOREK_SUITE_INSIDE_WALL_ROW_ALIGNMENT_V1"
    if marker in text:
        return

    lower_old = (
        "        if (i_start .lt. 0) i_start = 0\n"
        "      endif\n"
        "      do j = 1,nR_grid(n_off+i,1)\n"
    )
    lower_new = (
        "        if (i_start .lt. 0) i_start = 0\n"
        "      endif\n"
        "      " + marker + "\n"
        "      ! i_start indexes the previous row; cap this row to its remaining nodes.\n"
        "      if (i_start .gt. 0) then\n"
        "        nR_tmp = max(1, nR_grid(n_off+i-1,1)-i_start)\n"
        "        if (nR_grid(n_off+i,1) .gt. nR_tmp) then\n"
        "          write(*,*) 'JOREK-SUITE: reduced lower wall-grid row', n_off+i, &\n"
        "                     'from', nR_grid(n_off+i,1), 'to', nR_tmp, 'offset', i_start\n"
        "          nR_grid(n_off+i,1) = nR_tmp\n"
        "        endif\n"
        "      endif\n"
        "      do j = 1,nR_grid(n_off+i,1)\n"
    )

    upper_old = (
        "            i_start = j-1\n"
        "          endif\n"
        "        enddo\n"
        "      endif\n"
        "      do j = 1,nR_grid(n_off-i,1)\n"
    )
    upper_new = (
        "            i_start = j-1\n"
        "          endif\n"
        "        enddo\n"
        "      endif\n"
        "      ! i_start indexes the previous row; cap this row to its remaining nodes.\n"
        "      if (i_start .gt. 0) then\n"
        "        nR_tmp = max(1, nR_grid(n_off-i+1,1)-i_start)\n"
        "        if (nR_grid(n_off-i,1) .gt. nR_tmp) then\n"
        "          write(*,*) 'JOREK-SUITE: reduced upper wall-grid row', n_off-i, &\n"
        "                     'from', nR_grid(n_off-i,1), 'to', nR_tmp, 'offset', i_start\n"
        "          nR_grid(n_off-i,1) = nR_tmp\n"
        "        endif\n"
        "      endif\n"
        "      do j = 1,nR_grid(n_off-i,1)\n"
    )

    if lower_old not in text or upper_old not in text:
        lower_safe = "nR_grid(n_off+i-1,1)-i_start"
        upper_safe = "nR_grid(n_off-i+1,1)-i_start"
        if lower_safe in text and upper_safe in text:
            return
        raise BuildError(
            "cannot apply wall-grid row-alignment fix: "
            "grids/grid_inside_wall.f90 no longer matches the expected upstream structure"
        )

    if text.count(lower_old) != 1 or text.count(upper_old) != 1:
        raise BuildError(
            "cannot apply wall-grid row-alignment fix: "
            "ambiguous row-connection blocks in grids/grid_inside_wall.f90"
        )

    text = text.replace(lower_old, lower_new, 1)
    text = text.replace(upper_old, upper_new, 1)
    write_text(path, text)



def _apply_xpoint_intersection_guards(source: Path) -> None:
    """Fail cleanly when X-point grid construction requests a missing crossing.

    Upstream define_new_grid_points can index i_elm_find(2) after finding only
    one intersection, and its later Z-surface path can use element 1 without
    checking that any intersection was found.  Guard every such interpolation
    and abort the MPI job with a useful diagnostic instead of dereferencing an
    uninitialised element index.  This does not repair a bad equilibrium; it
    makes the geometry failure explicit and reproducible.
    """
    path = source / "grids" / "grid_utils" / "define_new_grid_points.f90"
    if not path.is_file():
        return
    text = read_text(path)
    marker = "! JOREK_SUITE_XPOINT_INTERSECTION_GUARD_V1"
    if marker in text:
        return

    second_call = re.search(
        r"(?im)^\s*call\s+interp_RZ\(node_list,\s*element_list,\s*i_elm_find\(2\)",
        text,
    )
    if not second_call:
        # A newer upstream source may already have removed this access.
        return

    if not re.search(r"(?im)^\s*use\s+equil_info\s*$", text):
        raise BuildError(
            "cannot apply X-point intersection safety guard: "
            "grids/grid_utils/define_new_grid_points.f90 has changed its imports"
        )
    if not re.search(
        r"(?im)^\s*integer\s*::\s*i,\s*j,\s*k,\s*m,\s*i_elm_find\(8\),\s*i_find\s*$",
        text,
    ):
        raise BuildError(
            "cannot apply X-point intersection safety guard: "
            "the local integer declaration in define_new_grid_points.f90 has changed"
        )

    text = re.sub(
        r"(?im)^(\s*use\s+equil_info\s*)$",
        r"\1\nuse mpi_mod, only: MPI_COMM_WORLD, MPI_ABORT",
        text,
        count=1,
    )
    text = re.sub(
        r"(?im)^(\s*integer\s*::\s*i,\s*j,\s*k,\s*m,\s*i_elm_find\(8\),\s*i_find)\s*$",
        r"\1, ierr_abort",
        text,
        count=1,
    )

    # This loop has conditional find_Z_surface/find_theta_surface calls. Reset
    # i_find each pass so an omitted search cannot reuse the previous angle's
    # intersection count and element indices.
    loop_pattern = re.compile(
        r"(?m)^(\s*do\s+j=1,n_tht)\s*\n\s*\n(\s*if\s*\(nwpts%Z_sep\(j\)\s*\.le\.\s*ES%Z_axis\)\s+then)"
    )
    text, loop_count = loop_pattern.subn(r"\1\n  i_find = 0\n\n\2", text, count=1)
    if loop_count != 1:
        raise BuildError(
            "cannot apply X-point intersection safety guard: "
            "the Z-separatrix loop in define_new_grid_points.f90 has changed"
        )

    # The old early return leaves a partially filled nwpts structure. Abort
    # collectively instead; only rank zero constructs this grid.
    no_hit = (
        "if (i_find .lt. 1) then\n"
        "      write(*,*) 'ERROR: X-point grid found no surface intersection; xcase,j=', xcase, j\n"
        "      call MPI_ABORT(MPI_COMM_WORLD, 1, ierr_abort)\n"
        "    endif"
    )
    text, no_hit_count = re.subn(
        r"(?im)^\s*if\s*\(\s*i_find\s*\.eq\.\s*0\s*\)\s*return\s*$",
        no_hit,
        text,
    )
    if no_hit_count < 1:
        raise BuildError(
            "cannot apply X-point intersection safety guard: "
            "the original i_find==0 return was not found"
        )

    # Guard all first/second intersection interpolations.  The second one is
    # valid only when the search actually returned at least two crossings.
    call_pattern = re.compile(
        r"(?im)^(\s*)call\s+interp_RZ\(node_list,\s*element_list,\s*i_elm_find\(([12])\)"
    )
    def add_guard(match: re.Match) -> str:
        indent = match.group(1)
        required = int(match.group(2))
        return (
            f"{indent}if (i_find .lt. {required}) then\n"
            f"{indent}  write(*,*) 'ERROR: X-point grid needs', {required}, "
            f"'intersection(s); found', i_find, 'xcase,j=', xcase, j\n"
            f"{indent}  call MPI_ABORT(MPI_COMM_WORLD, 1, ierr_abort)\n"
            f"{indent}endif\n"
            f"{match.group(0)}"
        )
    text, guarded_calls = call_pattern.subn(add_guard, text)
    if guarded_calls < 2:
        raise BuildError(
            "cannot apply X-point intersection safety guard: "
            "fewer than two intersection interpolation sites were found"
        )

    text = text.replace(
        "subroutine define_new_grid_points(node_list, element_list, flux_list, xcase, n_grids, stpts, sigmas, nwpts)\n",
        "subroutine define_new_grid_points(node_list, element_list, flux_list, xcase, n_grids, stpts, sigmas, nwpts)\n"
        + marker + "\n",
        1,
    )
    write_text(path, text)
CONVERT2VTK_EXTRA_FILES_PATCH_MARKER = "# JOREK-SUITE PATCH: parse actual *_file namelist assignments"
CONVERT2VTK_EXTRA_FILES_HELPER = "jorek_suite_extra_files.awk"
CONVERT2VTK_COPY_PATHS_PATCH_MARKER = "# JOREK-SUITE PATCH: preserve relative extra-file paths"
CONVERT2VTK_OUTPUT_CHECK_PATCH_MARKER = "# JOREK-SUITE PATCH: verify VTK output before moving it"
CONVERT2VTK_ADAS_DIR_PATCH_MARKER = "# JOREK-SUITE PATCH: stage ADAS data under a short worker-relative path"
CONVERT2VTK_ADAS_DIR_HELPER = "convert2vtk_adas_dir.awk"


def _write_staged_text(path: Path, content: str) -> None:
    """Replace a staged file without writing through a source-tree hard link."""
    mode = path.stat().st_mode & 0o7777 if path.exists() else None
    if path.exists():
        path.unlink()
    write_text(path, content)
    if mode is not None:
        os.chmod(path, mode)


def _apply_convert2vtk_extra_files_fix(source: Path) -> None:
    """Patch convert2vtk.sh in a staged JOREK tree without touching the checkout."""
    util_dir = source / "util"
    converter = util_dir / "convert2vtk.sh"
    if not converter.is_file():
        return

    helper_source = (
        Path(__file__).resolve().parent.parent
        / "patches" / "jorek" / "convert2vtk_extra_files.awk"
    )
    if not helper_source.is_file():
        raise BuildError(
            "JOREK convert2vtk compatibility patch is missing: %s" % helper_source
        )

    helper_target = util_dir / CONVERT2VTK_EXTRA_FILES_HELPER
    text = read_text(converter)
    if CONVERT2VTK_EXTRA_FILES_PATCH_MARKER in text:
        helper_target.parent.mkdir(parents=True, exist_ok=True)
        _write_staged_text(helper_target, read_text(helper_source))
        return

    lines = text.splitlines()
    candidates = [
        index for index, line in enumerate(lines)
        if line.lstrip().startswith("copyfiles=`grep _file $infile")
    ]
    if not candidates:
        # A newer upstream version may already have replaced this parser.
        return
    if len(candidates) != 1:
        raise BuildError(
            "expected one legacy copyfiles parser in %s, found %d"
            % (converter, len(candidates))
        )

    index = candidates[0]
    indent = lines[index][:len(lines[index]) - len(lines[index].lstrip())]
    lines[index:index + 1] = [
        indent + CONVERT2VTK_EXTRA_FILES_PATCH_MARKER,
        indent + 'copyfiles=$(awk -f "$SCRIPTDIR/%s" "$infile")'
        % CONVERT2VTK_EXTRA_FILES_HELPER,
    ]
    newline = "\r\n" if "\r\n" in text else "\n"
    patched = newline.join(lines)
    if text.endswith(("\n", "\r")):
        patched += newline
    _write_staged_text(converter, patched)
    helper_target.parent.mkdir(parents=True, exist_ok=True)
    _write_staged_text(helper_target, read_text(helper_source))


def _apply_convert2vtk_copy_paths_fix(source: Path) -> None:
    """Preserve relative input-file paths and reject missing VTK output."""
    converter = source / "util" / "convert2vtk.sh"
    if not converter.is_file():
        return

    text = read_text(converter)
    original = text

    if CONVERT2VTK_COPY_PATHS_PATCH_MARKER not in text:
        old_copy = "      cp $startDir/$copyfile ."
        if old_copy in text:
            new_copy = "\n".join([
                "      " + CONVERT2VTK_COPY_PATHS_PATCH_MARKER,
                '      if [[ "$copyfile" = /* ]]; then',
                "        # Absolute paths are already valid from every thread directory.",
                "        continue",
                "      fi",
                '      if [[ "$copyfile" == "$local_tmp_dir0/"* ]]; then',
                '        cp -p "$startDir/$copyfile" "$(basename "$copyfile")"',
                "        continue",
                "      fi",
                '      copy_parent=$(dirname "$copyfile")',
                '      mkdir -p "$copy_parent"',
                '      cp -p "$startDir/$copyfile" "$copyfile"',
            ])
            text = text.replace(old_copy, new_copy, 1)

    if CONVERT2VTK_OUTPUT_CHECK_PATCH_MARKER not in text:
        old_run = '    $binary < $infile > ./log 2>&1\n    if [ $? -ne 0 ]; then'
        new_run = "\n".join([
            "    " + CONVERT2VTK_OUTPUT_CHECK_PATCH_MARKER,
            "    rm -f jorek_tmp.vtk",
            '    $binary < "$infile" > ./log 2>&1',
            "    binary_status=$?",
            '    if [ "$binary_status" -ne 0 ] || [ ! -s jorek_tmp.vtk ]; then',
        ])
        if old_run in text:
            text = text.replace(old_run, new_run, 1)
            old_log = "        cat ./log\n"
            new_log = "\n".join([
                "        cat ./log",
                '        if [ "$binary_status" -eq 0 ]; then',
                '          echo "ERROR: jorek2vtk returned success but did not create a non-empty jorek_tmp.vtk."',
                "        else",
                '          echo "ERROR: jorek2vtk exited with status $binary_status."',
                "        fi",
                "",
            ])
            if old_log not in text:
                raise BuildError(
                    "could not locate convert2vtk.sh error-log insertion point in %s"
                    % converter
                )
            text = text.replace(old_log, new_log, 1)

    text = text.replace(
        "    mv jorek_tmp.vtk $targetFile",
        '    mv "jorek_tmp.vtk" "$targetFile"',
        1,
    )

    if text != original:
        _write_staged_text(converter, text)



def _apply_convert2vtk_adas_dir_fix(source: Path) -> None:
    """Stage OpenADAS in each VTK worker and shorten its namelist path."""
    converter = source / "util" / "convert2vtk.sh"
    if not converter.is_file():
        return

    helper_source = (
        Path(__file__).resolve().parent.parent
        / "patches" / "jorek" / CONVERT2VTK_ADAS_DIR_HELPER
    )
    if not helper_source.is_file():
        raise BuildError(
            "JOREK OpenADAS path compatibility helper is missing: %s" % helper_source
        )

    helper_target = converter.parent / CONVERT2VTK_ADAS_DIR_HELPER
    text = read_text(converter)

    if CONVERT2VTK_ADAS_DIR_PATCH_MARKER not in text:
        source_anchor = "sourceDir=" + chr(96) + "readlink -f ." + chr(96) + "\n"
        if text.count(source_anchor) != 1:
            raise BuildError(
                "could not locate convert2vtk.sh source-directory setup in %s"
                % converter
            )
        adas_setup = "\n".join([
            "  " + CONVERT2VTK_ADAS_DIR_PATCH_MARKER,
            'adas_dir_value=""',
            'adas_source_dir=""',
            'vtk_worker_infile="$infile"',
            'if ! adas_dir_value=$(awk -v mode=extract -f "$SCRIPTDIR/%s" "$infile"); then'
            % CONVERT2VTK_ADAS_DIR_HELPER,
            '  echo "ERROR: could not parse adas_dir from $infile."',
            "  exit 1",
            "fi",
            'if [ "$adas_dir_value" = "none" ]; then adas_dir_value=""; fi',
            'if [ -n "$adas_dir_value" ]; then',
            '  case "$adas_dir_value" in',
            '    "~/"*) adas_dir_value="$HOME/$(printf "%s" "$adas_dir_value" | cut -c3-)" ;;',
            '    "~") adas_dir_value="$HOME" ;;',
            "  esac",
            '  if [[ "$adas_dir_value" == /* ]]; then',
            '    adas_source_dir=$(readlink -f "$adas_dir_value")',
            "  else",
            '    adas_source_dir=$(readlink -f "$sourceDir/$adas_dir_value")',
            "  fi",
            '  if [ -z "$adas_source_dir" ] || [ ! -d "$adas_source_dir" ]; then',
            '    echo "ERROR: adas_dir does not resolve to an existing directory: $adas_dir_value"',
            "    exit 1",
            "  fi",
            '  vtk_worker_infile="./jorek2vtk.in"',
            "fi",
        ])
        text = text.replace(source_anchor, source_anchor + adas_setup + "\n", 1)

        worker_anchor = (
            "for i in " + chr(96) + "seq $nthreads" + chr(96) + "; do\n"
            '  tmpdir[$i]="$local_tmp_dir/thread_$i"\n'
            "  mkdir -p " + chr(36) + "{tmpdir[$i]}\n"
            "done"
        )
        if text.count(worker_anchor) != 1:
            raise BuildError(
                "could not locate convert2vtk.sh worker-directory setup in %s"
                % converter
            )
        worker_setup = (
            "for i in " + chr(96) + "seq $nthreads" + chr(96) + "; do\n"
            '  thread_dir="$local_tmp_dir/thread_$i"\n'
            '  tmpdir[$i]="$thread_dir"\n'
            '  mkdir -p "$thread_dir"\n'
            '  if [ -n "$adas_source_dir" ]; then\n'
            '    ln -s "$adas_source_dir" "$thread_dir/adas" || { echo "ERROR: cannot stage ADAS directory in $thread_dir"; cleanup 1; }\n'
            '    awk -v mode=rewrite -v replacement="./adas/" -f "$SCRIPTDIR/%s" "$infile" > "$thread_dir/jorek2vtk.in" || { echo "ERROR: cannot prepare worker-local ADAS input"; cleanup 1; }\n'
            "  fi\n"
            "done" % CONVERT2VTK_ADAS_DIR_HELPER
        )
        text = text.replace(worker_anchor, worker_setup, 1)

        run_anchor = '    $binary < "$infile" > ./log 2>&1'
        if text.count(run_anchor) != 1:
            raise BuildError(
                "could not locate convert2vtk.sh diagnostic invocation in %s"
                % converter
            )
        text = text.replace(
            run_anchor,
            '    "$binary" < "$vtk_worker_infile" > ./log 2>&1',
            1,
        )
        _write_staged_text(converter, text)

    _write_staged_text(helper_target, read_text(helper_source))

def _apply_initial_equilibrium_export_fix(source: Path) -> None:
    """Prevent concurrent serial writes of the initial R/Z restart file."""
    path = source / "jorek2_main.f90"
    if not path.is_file():
        return

    text = read_text(path)
    old = (
        "        if (.not. freeboundary) then\n"
        "          fileout = 'jorek_equil_rz'\n"
        "          call export_restart(node_list, element_list, fileout)\n"
        "        end if"
    )
    new = (
        "        if (.not. freeboundary) then\n"
        "          ! Only the root rank owns the complete equilibrium state.\n"
        "          if (my_id == 0) then\n"
        "            fileout = 'jorek_equil_rz'\n"
        "            call export_restart(node_list, element_list, fileout)\n"
        "          end if\n"
        "          call MPI_Barrier(MPI_COMM_WORLD,ierr)\n"
        "        end if"
    )
    count = text.count(old)
    if count == 0:
        # Already patched or a different upstream implementation.
        return
    if count != 1:
        raise BuildError("ambiguous initial equilibrium export in %s" % path)
    _write_staged_text(path, text.replace(old, new, 1))

def stage_source(jorek_root: Path, destination: Path, spec: VariantSpec) -> Path:
    destination = ensure_dir(destination)
    marker = destination / ".jorek-variant"
    if marker.exists() and marker.read_text(encoding="utf-8", errors="replace").strip() == spec.build_key():
        # This utility-script-only patch is also applied to cached source trees.
        # It does not invalidate or rebuild the compiled Fortran objects.
        _apply_convert2vtk_extra_files_fix(destination)
        _apply_convert2vtk_copy_paths_fix(destination)
        _apply_convert2vtk_adas_dir_fix(destination)
        return destination
    if any(destination.iterdir()):
        shutil.rmtree(destination)
        ensure_dir(destination)
    copy_tree(jorek_root, destination)
    # Ensure the mutable configuration files are independent copies, not hard
    # links into the original checkout.
    for relative in ("models/mod_settings.f90", "models/model%s/mod_model_settings.f90" % spec.model):
        source = jorek_root / relative
        target = destination / relative
        if target.exists():
            target.unlink()
        shutil.copy2(source, target)
    patch_settings(destination, spec)
    _apply_source_compatibility_fixes(destination, spec)
    _apply_initial_equilibrium_export_fix(destination)
    _apply_convert2vtk_extra_files_fix(destination)
    _apply_convert2vtk_copy_paths_fix(destination)
    _apply_convert2vtk_adas_dir_fix(destination)
    marker = destination / ".jorek-variant"
    marker.write_text(spec.build_key() + "\n", encoding="utf-8")
    return destination


# ---------------------------------------------------------------------------
# Dependency layout for the makefile
# ---------------------------------------------------------------------------
class DepLayout:
    """Locate headers and static libraries supplied by deps.py or the host."""

    def __init__(
        self,
        prefixes: Sequence[Path],
        platform: PlatformInfo,
        mpi_prefix: Optional[Path] = None,
        imas_root: Optional[Path] = None,
        catalyst_root: Optional[Path] = None,
    ) -> None:
        self.prefixes = [Path(p) for p in prefixes]
        self.platform = platform
        self.mpi_prefix = Path(mpi_prefix) if mpi_prefix else None
        self.imas_root = Path(imas_root) if imas_root else None
        self.catalyst_root = Path(catalyst_root) if catalyst_root else None

    def find(self, relative: str) -> Optional[Path]:
        for prefix in self.prefixes:
            candidate = prefix / relative
            if candidate.exists():
                return candidate
            hits = list(prefix.rglob(Path(relative).name))
            for hit in hits:
                if hit.is_file():
                    return hit
        return None

    def lib(self, name: str) -> Path:
        # Prefer the conventional lib directories.  Do not recursively scan
        # arbitrary source trees: a source checkout may contain unrelated,
        # empty test archives with the same basename.
        for prefix in self.prefixes:
            for sub in ("lib", "lib64", "lib/static", "."):
                candidate = prefix / sub / name
                if candidate.exists() and candidate.stat().st_size > 8:
                    return candidate
        hits = []
        for prefix in self.prefixes:
            for sub in ("lib", "lib64"):
                base = prefix / sub
                if base.exists():
                    hits.extend(base.rglob(name))
        if hits:
            for hit in hits:
                if hit.stat().st_size > 8 and "rust" not in str(hit).lower() and "vcpkg" not in str(hit).lower():
                    return hit
        raise BuildError("static library %s not found in dependency prefixes: %s" % (name, ", ".join(map(str, self.prefixes))))

    def include(self, name: str) -> Optional[Path]:
        for prefix in self.prefixes:
            candidate = prefix / "include" / name
            if candidate.exists():
                return candidate
            hits = list((prefix / "include").rglob(name)) if (prefix / "include").exists() else []
            if hits:
                return hits[0]
        return None

    def mpi_include(self) -> Path:
        if self.mpi_prefix and (self.mpi_prefix / "include" / "mpi.h").exists():
            return self.mpi_prefix / "include"
        found = self.find("include/mpi.h") or self.find("mpi.h")
        if found:
            return found.parent
        raise BuildError("MPI headers not found; pass --mpi-prefix or build mpich")

    def mpi_libdir(self) -> Path:
        if self.mpi_prefix and any((self.mpi_prefix / "lib").glob("libmpi.*")):
            return self.mpi_prefix / "lib"
        found = self.find("lib/libmpi.a") or self.find("libmpi.a")
        if found:
            return found.parent
        raise BuildError("MPI libraries not found; pass --mpi-prefix or build mpich")

    def hdf5_include(self) -> Path:
        found = self.include("hdf5.h")
        if not found:
            raise BuildError("HDF5 headers not found")
        return found.parent

    def fftw_include(self) -> Path:
        found = self.include("fftw3.h")
        if not found:
            raise BuildError("FFTW headers not found")
        return found.parent

    def fftw_prefix(self) -> Path:
        return self.fftw_include().parent

    def mumps_include(self) -> Path:
        found = self.include("dmumps_struc.h")
        if not found:
            raise BuildError("MUMPS headers not found")
        return found.parent

    def zlib_lib(self) -> Optional[Path]:
        try:
            return self.lib("libz.a")
        except BuildError:
            return None

    def static_libs(self, names: Sequence[str]) -> List[str]:
        result = []
        for name in names:
            result.append(str(self.lib(name)))
        return result


# ---------------------------------------------------------------------------
# Make-based builder
# ---------------------------------------------------------------------------
class MakeBuilder:
    def __init__(
        self,
        jorek_root: Path,
        spec: VariantSpec,
        layout: DepLayout,
        fc: str,
        cc: str,
        cxx: str,
        jobs: int = 1,
        keep_source: bool = False,
        dry_run: bool = False,
        log_dir: Optional[Path] = None,
        extra_libs: Sequence[str] = (),
        full_static: bool = False,
    ) -> None:
        self.jorek_root = jorek_root
        self.spec = spec
        self.layout = layout
        self.fc = fc
        self.cc = cc
        self.cxx = cxx
        self.jobs = max(1, jobs)
        self.keep_source = keep_source
        self.dry_run = dry_run
        self.log_dir = log_dir
        self.extra_libs = list(extra_libs)
        self.full_static = full_static
        if full_static and not layout.platform.is_macos:
            # -static already statically links libgfortran/libgcc/libstdc++.
            # The -static-lib* driver flags inject -Bdynamic afterwards and
            # break the final implicit -lm/-lc resolution.
            self.extra_libs = [
                item for item in self.extra_libs
                if not item.startswith("-static-lib")
            ]
        self.fc_family = self._compiler_family(fc)

    @staticmethod
    def _compiler_family(compiler: str) -> str:
        try:
            proc = _captured_run([compiler, "--version"], merge_stderr=True)
            text = proc.stdout.decode("utf-8", "replace").lower()
        except OSError:
            return "unknown"
        if "intel" in text or "ifort" in text or "oneapi" in text:
            return "intel"
        if "gnu" in text or "gcc" in text or "gfortran" in text:
            return "gnu"
        if "nvidia" in text or "nvfortran" in text:
            return "nvidia"
        return "unknown"

    def makefile_inc(self) -> str:
        spec = self.spec
        feature = spec.features
        layout = self.layout
        model_number = spec.model
        lines = [
            "# Generated by build-jorek/build.py -- do not edit.",
            "MODEL = model%s" % model_number,
            "FC = %s" % self.fc,
            "CC = %s" % self.cc,
            "CXX = %s" % self.cxx,
            "DEBUG = %d" % (1 if feature.debug else 0),
            "",
        ]
        if self.fc_family == "intel":
            lines.append("FFLAGS += -r8 -O3")
            if feature.debug:
                lines[-1] = "FFLAGS += -O0 -g -check all -traceback"
        elif self.fc_family == "nvidia":
            lines.append("FFLAGS += -r8 -O3")
        else:
            lines.append("FFLAGS += -fdefault-real-8 -fdefault-double-8 -ffree-line-length-none -fallow-argument-mismatch")
            if feature.debug:
                lines[-1] += " -g -O0 -fcheck=all -fbacktrace"
            else:
                lines[-1] += " -O3"
        lines.append("CFLAGS += -O2 -fPIC")
        lines.append("CXXFLAGS += -O2 -fPIC")
        lines.append("LIBS += -lm")
        lines.append("")
        solver = feature.solver
        lines.append("USE_HIPS = %d" % (1 if solver == "hips" else 0))
        lines.append("USE_PASTIX = %d" % (1 if solver == "pastix5" else 0))
        lines.append("USE_PASTIX_MURGE = %d" % (1 if solver == "pastix5" and feature.enabled("murge") else 0))
        lines.append("USE_PASTIX6 = %d" % (1 if solver in ("pastix6", "all") else 0))
        lines.append("USE_MUMPS = %d" % (1 if solver in ("mumps", "all") else 0))
        lines.append("USE_WSMP = %d" % (1 if solver == "wsmp" else 0))
        lines.append("USE_STRUMPACK = %d" % (1 if solver in ("strumpack", "all") else 0))
        lines.append("USE_HDF5 = %d" % (1 if feature.enabled("hdf5") else 0))
        lines.append("USE_FFTW = %d" % (1 if feature.enabled("fftw") else 0))
        lines.append("USE_DOMM = %d" % (1 if feature.enabled("domm") else 0))
        lines.append("USE_EXT_FIELD = %d" % (1 if feature.enabled("ext_field") else 0))
        lines.append("USE_BLOCK = %d" % (1 if feature.enabled("block") else 0))
        lines.append("USE_NO_TREE = %d" % (1 if feature.enabled("no_tree") else 0))
        lines.append("USE_QUADTREE = %d" % (1 if feature.enabled("quadtree") else 0))
        lines.append("USE_DIRECT_CONSTRUCTION = %d" % (1 if feature.enabled("direct") else 0))
        lines.append("USE_COMPLEX_PRECOND = %d" % (1 if feature.enabled("complex_precond") else 0))
        lines.append("USE_INTSIZE64 = %d" % (1 if feature.enabled("int64") else 0))
        lines.append("USE_BOOST = %d" % (1 if feature.enabled("boost") else 0))
        lines.append("USE_STD_BESSELK = %d" % (1 if feature.enabled("std_besselk") else 0))
        lines.append("USE_BICGSTAB = %d" % (1 if feature.enabled("bicgstab") else 0))
        lines.append("USE_TASKLOOP = %d" % (1 if feature.enabled("taskloop") else 0))
        lines.append("")
        lines.append("INCLUDES += -I%s" % layout.mpi_include())
        mpi_libdir = layout.mpi_libdir()
        mpi_archives = []
        for name in ("libmpifort.a", "libmpi.a", "libpmpi.a"):
            candidate = mpi_libdir / name
            if candidate.exists():
                mpi_archives.append(str(candidate))
        if mpi_archives:
            lines.append("LIBS += %s" % " ".join(mpi_archives))
        else:
            lines.append("LIBS += -L%s -lmpi -lmpifort" % mpi_libdir)
        # HDF5
        if feature.enabled("hdf5"):
            hdf5_libs = ["libhdf5_hl_fortran.a", "libhdf5_fortran.a", "libhdf5_hl.a",
                         "libhdf5.a", "libhdf5hl_fortran.a"]
            selected = []
            for name in hdf5_libs:
                try:
                    selected.append(str(layout.lib(name)))
                except BuildError:
                    pass
            # Preserve ordering and remove duplicates.
            dedup = []
            for item in selected:
                if item not in dedup:
                    dedup.append(item)
            lines.append("HDF5INCLUDE = %s" % layout.hdf5_include())
            lines.append("HDF5LIB = %s" % " ".join(dedup))
            zlib = layout.zlib_lib()
            if zlib:
                lines.append("HDF5LIB += %s" % zlib)
            for extra in ("libsz.a", "libaec.a"):
                try:
                    lines.append("HDF5LIB += %s" % layout.lib(extra))
                except BuildError:
                    pass
            lines.append("HDF5LIB += -ldl")
        else:
            lines.append("USE_HDF5 = 0")
        # FFTW
        if feature.enabled("fftw"):
            lines.append("USE_FFTW = 1")
            lines.append("FFTW_HOME = %s" % layout.fftw_prefix())
            lines.append("INC_FFTW = -I%s" % layout.fftw_include())
            fftw = []
            for name in ("libfftw3.a", "libfftw3_threads.a", "libfftw3_omp.a"):
                try:
                    fftw.append(str(layout.lib(name)))
                except BuildError:
                    pass
            lines.append("LIBFFTW = %s" % " ".join(fftw))
        else:
            lines.append("USE_FFTW = 0")
        # Linear algebra
        blas = layout.lib("libopenblas.a")
        lines.append("LIBLAPACK = %s" % blas)
        lines.append("LIBBLAS =")
        try:
            lines.append("LIBDIERCKX = %s" % layout.lib("libdierckx.a"))
        except BuildError:
            lines.append("LIBDIERCKX =")
        # Solver-specific block
        if solver in ("mumps", "all"):
            lines.extend(self._mumps_block())
        if solver in ("pastix6", "all"):
            lines.extend(self._pastix6_block())
        if solver == "pastix5":
            lines.extend(self._pastix5_block())
        if solver in ("strumpack", "all"):
            lines.extend(self._strumpack_block())
        if solver == "wsmp":
            try:
                lines.append("LIB_WSMP = %s" % layout.lib("libpwsmp64.a"))
            except BuildError:
                lines.append("# WSMP is proprietary; supply libpwsmp64.a in a --dep-prefix")
        if solver == "hips":
            try:
                lines.append("LIBHIPS = %s" % layout.lib("libhips.a"))
                lines.append("INCHIPS = -I%s" % (layout.include("hips.h").parent if layout.include("hips.h") else ""))
            except BuildError:
                lines.append("# HIPS is legacy; supply libhips.a in a --dep-prefix")
        if solver == "none":
            lines.append("# No direct solver backend selected; JOREK needs one at run time.")
        if feature.enabled("boost"):
            try:
                lines.append("LIB_BOOST = %s" % layout.lib("libboost_math_tr1.a"))
                lines.append("INC_BOOST = -I%s" % layout.include("boost/math/special_functions/bessel.hpp").parents[2])
            except (BuildError, AttributeError):
                pass
        # Feature defines handled by defaults.mk for the standard switches; add
        # the ones that defaults.mk has no variable for.
        extra = []
        for name in ("jec", "jec2diag"):
            if feature.enabled(name):
                extra.append(BOOLEAN_FEATURES[name][1])
        if extra:
            lines.append("FFLAGS += %s" % " ".join(extra))
        if feature.enabled("imas"):
            if not layout.imas_root:
                raise BuildError("IMAS feature requested but --imas-root was not supplied")
            lines.append("USE_IMAS = 1")
            lines.append("IMASINCLUDE = -I%s/include" % layout.imas_root)
            lines.append("IMASLIB = -L%s/lib -limas" % layout.imas_root)
        if feature.enabled("catalyst"):
            if not layout.catalyst_root:
                raise BuildError("Catalyst feature requested but --catalyst-root was not supplied")
            lines.append("USE_CATALYST = 1")
            lines.append("CATALYSTINCLUDE = -I%s/include" % layout.catalyst_root)
            lines.append("CATALYSTLIB = -L%s/lib -lcatalyst" % layout.catalyst_root)
        try:
            lines.append("LIBS += %s" % layout.lib("libomp.a"))
        except BuildError:
            pass
        if self.extra_libs:
            lines.append("LIBS += %s" % " ".join(self.extra_libs))
        for name in ("libhwloc.a", "libpciaccess.a"):
            try:
                lines.append("LIBS += %s" % layout.lib(name))
            except BuildError:
                pass
        if layout.platform.is_macos:
            lines.append("LIBS += -lxml2 -llzma -framework IOKit -framework CoreFoundation -framework OpenCL")
        # Several solver backends can pull overlapping graph-ordering
        # support objects (METIS/GKlib) into one static executable.  Permit
        # equivalent duplicate definitions when multiple direct solvers are
        # deliberately linked together.
        if solver == "all":
            lines.append("LIBS += -Wl,--allow-multiple-definition")
        if self.full_static and not layout.platform.is_macos:
            # The link rule is $(FC) $(FLAGS) ... $(LIBS), with the compiler's
            # implicit -lm before LIBS.  Put -static in FLAGS so it also covers
            # the compiler's own libc/libm references; putting it at the end of
            # LIBS makes the linker resolve -lm dynamically first and then fail
            # with "attempted static link of dynamic object".
            lines.append("FLAGS += -static")
        if layout.platform.is_windows:
            lines.append("LIBS += -static-libgcc -static-libstdc++")
        lines.append("LIBS += %s -lstdc++" % ("-qopenmp" if self.fc_family == "intel" else "-fopenmp"))
        lines.append("")
        return "\n".join(lines)

    def _mumps_block(self) -> List[str]:
        layout = self.layout
        libs = layout.static_libs(("libdmumps.a", "libmumps_common.a", "libpord.a", "libscalapack.a"))
        # MUMPS archives reference METIS/SCOTCH symbols.  They must appear
        # after libdmumps.a/libmumps_common.a on the link line, otherwise a
        # static link leaves those symbols unresolved.
        ordering_libs = []
        for name in ("libmetis.a", "libGKlib.a", "libscotch.a", "libscotcherr.a", "libesmumps.a"):
            try:
                ordering_libs.append(str(layout.lib(name)))
            except BuildError:
                pass
        lines = [
            "LIB_MUMPS = %s" % " ".join(libs[:2] + ordering_libs),
            "ORDLIB = %s" % libs[2],
            "SCALAP = %s" % libs[3],
            "BLACS =",
            "INC_MUMPS = %s" % layout.mumps_include(),
        ]
        return lines

    def _pastix6_block(self) -> List[str]:
        layout = self.layout
        names = ("libpastix.a", "libspm.a", "libpastix_kernels.a",
                 "libmetis.a", "libGKlib.a", "libscalapack.a",
                 "libopenblas.a", "libomp.a", "libhwloc.a")
        libs = []
        for name in names:
            try:
                libs.append(str(layout.lib(name)))
            except BuildError:
                pass
        lines = [
            "PASTIX6_HOME = %s" % (layout.prefixes[0] if layout.prefixes else ""),
            "LIB_PASTIX = %s" % " ".join(libs),
            "LIB_PASTIX6_BLAS = %s" % layout.lib("libopenblas.a"),
            "INC_PASTIX = -I%s -I%s" % (
                layout.include("pastix.h").parent if layout.include("pastix.h") else "",
                layout.include("spm.h").parent if layout.include("spm.h") else ""),
            "USE_PASTIX6 = 1",
        ]
        return lines

    def _pastix5_block(self) -> List[str]:
        layout = self.layout
        libs = []
        for name in ("libpastix.a", "libmetis.a", "libGKlib.a",
                     "libopenblas.a", "libomp.a", "libhwloc.a"):
            try:
                libs.append(str(layout.lib(name)))
            except BuildError:
                pass
        inc = layout.include("pastix_fortran.h") or layout.include("pastix.h")
        murge = []
        try:
            murge.append(str(layout.lib("libpastix_murge.a")))
        except BuildError:
            pass
        return [
            "USE_PASTIX = 1",
            "PASTIX_MEMORY_USAGE = 0",
            "LIB_PASTIX = %s" % " ".join(libs),
            "LIB_PASTIX_MURGE = %s" % " ".join(murge),
            "LIB_PASTIX_BLAS = %s" % layout.lib("libopenblas.a"),
            "INC_PASTIX = -I%s" % (inc.parent if inc else ""),
        ]

    def _strumpack_block(self) -> List[str]:
        layout = self.layout
        lib = layout.lib("libstrumpack.a")
        inc = layout.include("StrumpackSparseSolverMPIDist.hpp").parent
        libs = [str(lib)]
        # STRUMPACK is built on METIS/GKlib, ScaLAPACK, BLAS and its OpenMP
        # runtime; static archives need these on the final link line.
        for name in ("libmetis.a", "libGKlib.a", "libscalapack.a",
                     "libopenblas.a", "libomp.a"):
            try:
                libs.append(str(layout.lib(name)))
            except BuildError:
                pass
        return [
            "USE_STRUMPACK = 1",
            "STRUMPACKLIB = %s" % " ".join(libs),
            "STRUMPACKINC = -I%s" % inc,
            # Put ScaLAPACK before OpenBLAS so the LAPACK auxiliary symbols
            # come from one archive rather than triggering a duplicate in
            # OpenBLAS (notably dcombssq).
            "LIBLAPACK = %s %s" % (
                layout.lib("libscalapack.a"), layout.lib("libopenblas.a")),
        ]

    def configure(self, source: Path) -> None:
        write_text(source / "Makefile.inc", self.makefile_inc())
        if self.fc_family == "gnu":
            # defaults.mk unconditionally adds the Intel-only -heap-arrays flag
            # for the stellarator models.  GNU Fortran rejects it (and reports
            # the confusing "-h" error).  Strip it only for GNU toolchains.
            defaults = source / "defaults.mk"
            if defaults.exists():
                text = read_text(defaults)
                if "-heap-arrays" in text:
                    write_text(defaults, text.replace(" -heap-arrays", "").replace("-heap-arrays", ""))

    def build(self, source: Path, targets: Sequence[str], env: Optional[Dict[str, str]] = None) -> Tuple[int, List[str]]:
        self.configure(source)
        log = (self.log_dir / (self.spec.name + "-make.log")) if self.log_dir else None
        args = ["make", "-j%d" % self.jobs] + list(targets)
        proc = run(args, cwd=source, env=env, log=log, dry_run=self.dry_run, check=False)
        # ``make`` writes diagnostics to stdout; the return code is what matters.
        built = []
        for target in targets:
            path = source / target
            if path.exists():
                built.append(str(path))
        return proc.returncode, built


# ---------------------------------------------------------------------------
# Static dependency verification
# ---------------------------------------------------------------------------
SYSTEM_PREFIXES = ("/usr/lib", "/System/Library", "/usr/lib64", "/lib", "/lib64", "/usr/local/lib")
WINDOWS_SYSTEM_DLLS = {
    "kernel32.dll", "user32.dll", "advapi32.dll", "ws2_32.dll", "shell32.dll", "ole32.dll",
    "oleaut32.dll", "crypt32.dll", "bcrypt.dll", "iphlpapi.dll", "psapi.dll", "version.dll",
    "mswsock.dll", "secur32.dll", "winmm.dll", "gdi32.dll", "rpcrt4.dll", "ntdll.dll",
    "msvcrt.dll", "ucrtbase.dll", "api-ms-win-crt-runtime-l1-1-0.dll",
}


def verify_static(path: Path, platform: PlatformInfo) -> Tuple[bool, List[str]]:
    """Return (ok, offending dynamic dependencies)."""
    path = Path(path)
    if not path.is_file():
        return False, ["missing executable"]
    if platform.is_linux:
        return _verify_linux(path)
    if platform.is_macos:
        return _verify_macos(path)
    if platform.is_windows:
        return _verify_windows(path)
    if platform.is_bsd:
        return _verify_bsd(path)
    return False, ["unsupported platform; could not verify"]


def _verify_linux(path: Path) -> Tuple[bool, List[str]]:
    readelf = which("readelf")
    if not readelf:
        return False, ["readelf unavailable; could not verify"]
    proc = _captured_run([readelf, "-d", str(path)])
    if proc.returncode != 0:
        return False, ["readelf failed; could not verify"]
    text = proc.stdout.decode("utf-8", "replace")
    needed = re.findall(r"\(NEEDED\)\s+Shared library:\s+\[([^\]]+)\]", text)
    offending = [x for x in needed if not _is_system_linux(x)]
    return not offending, offending


def _is_system_linux(name: str) -> bool:
    base = os.path.basename(name)
    allowed = {
        "libc.so.6", "libm.so.6", "libdl.so.2", "libpthread.so.0", "librt.so.1",
        "ld-linux-x86-64.so.2", "ld-linux-aarch64.so.1", "libgcc_s.so.1",
        "libresolv.so.2", "libutil.so.1", "libnsl.so.1", "libcrypt.so.1",
    }
    return base in allowed or base.startswith("ld-linux") or base.startswith("linux-vdso")


def _verify_macos(path: Path) -> Tuple[bool, List[str]]:
    otool = which("otool")
    if not otool:
        return False, ["otool unavailable; could not verify"]
    proc = _captured_run([otool, "-L", str(path)])
    if proc.returncode != 0:
        return False, ["otool failed; could not verify"]
    lines = proc.stdout.decode("utf-8", "replace").splitlines()[1:]
    offending = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        dep = line.split(" (compatibility")[0].strip()
        if dep.startswith(("/usr/lib/", "/System/Library/", "/Library/Apple/")):
            continue
        offending.append(dep)
    return not offending, offending


def _verify_windows(path: Path) -> Tuple[bool, List[str]]:
    objdump = which("objdump") or which("x86_64-w64-mingw32-objdump")
    if not objdump:
        return False, ["objdump unavailable; could not verify"]
    proc = _captured_run([objdump, "-p", str(path)])
    if proc.returncode != 0:
        return False, ["objdump failed; could not verify"]
    text = proc.stdout.decode("utf-8", "replace")
    dlls = re.findall(r"DLL Name:\s*(\S+)", text)
    offending = [dll for dll in dlls if dll.lower() not in WINDOWS_SYSTEM_DLLS and not dll.lower().startswith("api-ms-win-")]
    return not offending, offending


def _verify_bsd(path: Path) -> Tuple[bool, List[str]]:
    ldd = which("ldd")
    if not ldd:
        return False, ["ldd unavailable; could not verify"]
    proc = _captured_run([ldd, str(path)])
    text = proc.stdout.decode("utf-8", "replace")
    if "not a dynamic executable" in text or "statically linked" in text:
        return True, []
    if proc.returncode != 0:
        return False, ["ldd failed; could not verify"]
    deps = re.findall(r"=>\s+(\S+)", text)
    offending = [d for d in deps if not d.startswith(("/usr/lib", "/lib", "/usr/local/lib"))]
    return not offending, offending
