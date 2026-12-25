# Vendored dependencies

## Tomli 2.5.0

The unmodified pure-Python package in `tomli/` parses TOML configuration on
Python 3.9 without requiring a separate dependency installation. Its upstream
minimum Python version is 3.8. Import it with `from _vendor import tomli` when
`lib/` is on `sys.path`; use `tomli.loads`, `tomli.load`, and
`tomli.TOMLDecodeError`.

- Upstream: https://github.com/hukkin/tomli
- Release: https://pypi.org/project/tomli/2.5.0/
- Release metadata: https://pypi.org/pypi/tomli/2.5.0/json
- Source archive: https://files.pythonhosted.org/packages/b0/78/9ad63712633ed3ab5cc1a648d863d7e7da371e9425e209555a0fe711b695/tomli-2.5.0.tar.gz
- Archive SHA-256: `264507556cd8b8c8e7c6ee037cdf443a463f03f4c958e57195e3d369711b8ff6`
- License: MIT; upstream license text is preserved in `tomli/LICENSE`.

The archive hash was checked against the release metadata before copying only
`src/tomli/*.py`, `src/tomli/py.typed`, and `LICENSE`. No upstream build or
installation scripts were run. Package source files are unchanged.
