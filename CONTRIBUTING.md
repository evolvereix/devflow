# Contributing

## Before opening a change

Read [the skill design guide](docs/skill-design.md) before changing anything under
`plugins/devflow/skills/`. Keep changes focused and avoid including local configuration,
session data, credentials, generated files, or machine-specific paths.

## Local checks

```sh
bash -n install.sh
./bin/devflow-cli skill validate --all
python3 -m unittest discover -s tests -p 'test_*.py'
python3 build-cli.py
./dist/devflow-cli --version
```

Do not include real session files, client configuration, credentials, or generated
`dist/` output in a change. Add regression coverage for safety-sensitive behavior.

## Continuous integration

Pull requests, pushes to `main`, tags starting with `v`, and manual runs all use
the same checks on Ubuntu and macOS with Python 3.12. Both jobs check the installer
syntax, validate skills, run the core tests, and build and start the standalone CLI.
