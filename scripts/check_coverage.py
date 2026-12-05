"""Enforce Home Assistant's line coverage requirements per integration module."""

from pathlib import Path

from coverage import Coverage


def main() -> int:
    coverage = Coverage()
    coverage.load()
    coverage.report(show_missing=True)
    modules = Path("custom_components/grid_optimizer").rglob("*.py")
    passed = True
    for module in sorted(modules):
        _, statements, _, missed, _ = coverage.analysis2(str(module))
        if module.stem == "config_flow":
            meets_threshold = not missed
            requirement = "100%"
        else:
            meets_threshold = not statements or len(missed) * 20 < len(statements)
            requirement = "more than 95%"
        if not meets_threshold:
            print(f"{module}: needs {requirement} line coverage")
            passed = False
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
