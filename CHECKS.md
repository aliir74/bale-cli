# Repository checks

Install uv and Python 3.12. Run `bash .github/check.sh` from the repository root. The same command runs on pull requests and pushes to main.

Python is pinned in `.python-version` and packages in `uv.lock`. Tests run offline: a fake client replaces aiobale.Client, the session lives in a temporary folder, socket connections fail, and ffmpeg is not needed.

- Ruff checks lint, formatting and annotations on every function in `bale_user_cli` and `tests`. It rejects `Any` as a whole parameter or return type.
- ty checks static types. Warnings fail. Neither tool measures a type coverage percentage; `dict[str, Any]` is still used for decoded protobuf.
- Pytest requires 100% line and branch coverage across `bale_user_cli`, with no exclusions. Warnings fail, except one known Pydantic deprecation raised by aiobale.
- The final step builds a wheel in a temporary folder without publishing.

Coverage counts runtime code. The import block guarded by TYPE_CHECKING only runs in static analysis.
