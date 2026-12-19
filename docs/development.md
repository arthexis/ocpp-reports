# Maintainer development and validation

## Local preflight before opening a PR

Use one non-deploying command from a working checkout to catch template, syntax,
and Python regressions before using GitHub Actions as the first test environment:

```sh
python3 -m pip install -e '.[test]' ansible-core ansible-lint
bash scripts/preflight.sh              # full: unit tests + shell + Ansible + rendered service units
bash scripts/preflight.sh --quick      # fast static/artifact checks, no full test suite
```

Both modes render the dashboard systemd unit using Ansible's Jinja
`trim_blocks` setting, assert the `ExecStart` and `Restart` directives remain
separate, and invoke `systemd-analyze verify` when available. Neither mode
installs services, contacts running collectors, or modifies evidence databases.
CI runs the quick preflight first; Python tests and the four isolated deployment
roles only start after it passes. Isolated deployment failures automatically
print the generated dashboard unit, service state, and recent journal.
The full cross-repository contract test in CI additionally installs the
`ocpp-csms` producer at the revision pinned in CI; operators can do the same locally if needed.

## Python runtime coverage

Required PR CI runs the package, CLI, and producer-contract tests on Python
3.11 and 3.12, representing the current appliance and collector runtimes.
Python 3.13 remains available for exploratory compatibility testing via manual
CI dispatch with `include_python_313` enabled. It is not part of the required
PR matrix. The supported package Python range is unchanged.
