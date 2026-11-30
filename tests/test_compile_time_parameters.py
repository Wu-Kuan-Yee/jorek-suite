from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from jorek_build_studio.backend import inspect_checkout
from jorek_build_studio.compile_parameters import (
    load_parameter_preset,
    save_parameter_preset,
    validate_parameter_overrides,
)
from jorek_build_studio.config import build_arguments, validate_config
from jorek_build_studio.remote import RemoteProfileError, parse_remote_overrides
import jorek


class CompileTimeParameterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.parameters = {
            "n_nodes_max": 80001,
            "n_elements_max": 80001,
            "n_boundary_max": 5001,
            "n_pieces_max": 6001,
            "n_tor": 3,
            "n_plane": 32,
            "n_period": 1,
        }
        self.config = {
            "build_script": str(ROOT / "build.py"),
            "work_dir": "/tmp/jorek-compile-parameter-test",
            "compile_time_params": dict(self.parameters),
        }

    def test_all_build_actions_pass_dedicated_values_through_set(self) -> None:
        expected = ["%s=%s" % (name, value)
                    for name, value in sorted(self.parameters.items())]
        for action in ("build", "dist", "full", "matrix"):
            with self.subTest(action=action):
                args = build_arguments(self.config, action)
                actual = [
                    args[index + 1] for index, token in enumerate(args[:-1])
                    if token == "--set"
                ]
                self.assertEqual(actual, expected)

    def test_remote_build_arguments_keep_the_same_parameter_overrides(self) -> None:
        local_args = build_arguments(self.config, "dist")
        remote_config = dict(self.config)
        remote_config["work_dir"] = "/remote/jorek-build-work"
        remote_config["jorek_root"] = ""
        remote_args = build_arguments(remote_config, "dist")

        def fixed_values(args):
            return [
                args[index + 1] for index, token in enumerate(args[:-1])
                if token == "--set"
            ]

        self.assertEqual(fixed_values(local_args), fixed_values(remote_args))

    def test_config_validation_rejects_invalid_capacity_and_duplicate_override(self) -> None:
        invalid = dict(self.config)
        invalid["compile_time_params"] = {"n_nodes_max": 0}
        errors = validate_config(invalid)
        self.assertTrue(any("n_nodes_max must be positive" in item for item in errors))

        duplicate = dict(self.config)
        duplicate["set_params"] = "n_nodes_max=90001"
        errors = validate_config(duplicate)
        self.assertTrue(any("specified in both" in item for item in errors))

    def test_fixed_override_cannot_also_be_a_matrix_dimension(self) -> None:
        config = dict(self.config)
        config["param_grid"] = "n_nodes_max=80001,90001"
        errors = validate_config(config)
        self.assertTrue(any("cannot also be varied" in item for item in errors))

    def test_parameter_preset_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "parameters.json"
            save_parameter_preset(path, self.parameters)
            restored = load_parameter_preset(path, known_names=self.parameters)
            self.assertEqual(restored, self.parameters)
            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(payload["version"], 1)
            self.assertEqual(payload["format"], "jorek-build-studio-compile-time-parameters")

    def test_parameter_preset_rejects_unknown_names_and_invalid_values(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "bad.json"
            path.write_text(json.dumps({
                "format": "jorek-build-studio-compile-time-parameters",
                "version": 1,
                "parameters": {"n_nodes_max": 80001, "not_a_jorek_parameter": 12},
            }), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Unknown compile-time parameter"):
                load_parameter_preset(path, known_names={"n_nodes_max"})

        errors = validate_parameter_overrides({"n_tor": 4, "n_plane": 2})
        self.assertTrue(any("n_tor must be odd" in item for item in errors))

    def test_remote_profile_overrides_accept_compile_time_parameter_mapping(self) -> None:
        parsed = parse_remote_overrides(json.dumps({
            "compile_time_params": {"n_nodes_max": 90001, "n_elements_max": 90001},
        }))
        self.assertEqual(parsed["compile_time_params"]["n_nodes_max"], 90001)

        with self.assertRaises(RemoteProfileError):
            parse_remote_overrides(json.dumps({
                "compile_time_params": {"n_nodes_max": 0},
            }))

    def test_checkout_inspection_discovers_parameter_names_and_source_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            suite = root / "suite"
            (suite / "src").mkdir(parents=True)
            (suite / "build.py").write_text("pass\n", encoding="utf-8")
            (suite / "src" / "jorek.py").write_text(
                "HARDCODED_PARAMS = ('n_nodes_max', 'n_elements_max', 'n_tor', 'n_plane')\n"
                "DEFAULT_FEATURES = {}\n"
                "BOOLEAN_FEATURES = {}\n"
                "FAMILY_TOGGLES = {}\n"
                "MODELS = ('600',)\n",
                encoding="utf-8",
            )
            (suite / "src" / "deps.py").write_text("", encoding="utf-8")

            jorek_root = root / "jorek"
            model_dir = jorek_root / "models" / "model600"
            model_dir.mkdir(parents=True)
            (model_dir / "mod_model_settings.f90").write_text("", encoding="utf-8")
            (jorek_root / "models" / "mod_settings.f90").write_text(
                "integer, parameter :: n_nodes_max = 60001\n"
                "integer, parameter :: n_elements_max = 60001\n"
                "integer, parameter :: n_tor = 3\n"
                "integer, parameter :: n_plane = 8\n",
                encoding="utf-8",
            )

            catalog = inspect_checkout(
                str(suite / "build.py"), str(jorek_root)
            )
            defaults = {
                item["name"]: item["default"]
                for item in catalog["hardcoded_params"]
            }
            self.assertEqual(defaults, {
                "n_nodes_max": 60001,
                "n_elements_max": 60001,
                "n_tor": 3,
                "n_plane": 8,
            })

    def test_variant_build_key_changes_when_a_capacity_changes(self) -> None:
        first = jorek.VariantSpec(
            name="model600-capacity-test",
            model="600",
            features=jorek.FeatureSet(),
            params={"n_nodes_max": 60001},
            toggles={},
        )
        second = jorek.VariantSpec(
            name="model600-capacity-test",
            model="600",
            features=jorek.FeatureSet(),
            params={"n_nodes_max": 80001},
            toggles={},
        )
        self.assertNotEqual(first.build_key(), second.build_key())


if __name__ == "__main__":
    unittest.main()
