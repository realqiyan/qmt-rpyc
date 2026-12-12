# qmt-rpyc

The cross-platform client and Windows server support Python 3.9+. The server runs alongside full QMT (BigQMT) with 64-bit Python.

## Behavior to preserve

- RPC must [start without QMT](tests/test_startup_recovery.py). Health checks report `connected=False` until the bridge connects. Recover without restarting RPC.
- If order submission, cancellation or download task creation has an uncertain outcome, report `unknown` and never retry automatically.
- Reject batches with duplicate codes or more than `MAX_CODES` entries. Limit concurrency and return one result or error per code in input order.
- Check [cache coverage and freshness](docs/design/persistent-cache.md) independently of download completion.

## API and strategy changes

- Preserve the shipped [contract](src/qmt_rpyc/contracts/operations.py). Even adding an optional field changes the hash and [breaks compatibility](docs/versioning.md).
- Use frozen dataclasses for contracts and keep `__init__.py` for exports. Follow the [import boundaries](tests/test_architecture.py).
- Translate native fields inside the adapter. Return public models through [typed providers](src/qmt_rpyc/adapters/interfaces.py).
- Verify broker APIs against the deployed QMT build and local code. Do not consult public Xuntou API docs. Mark unverified behavior as unknown.
- Keep [diagnostics](docs/api/debug.md) authenticated, opt-in and separate from the public API. Only allowlisted read-only QMT methods may run via diagnostics.
- Edit the [strategy modules](src/qmt_rpyc/adapters/bigqmt/strategy.py) in UTF-8. The generated GBK file must run on QMT's Python 3.6. Check syntax and encoding with `python scripts/build_bigqmt_strategy.py --output <path>`.

## Setup, Run, and Test Commands

### Portable tests on macOS or Linux

```bash
bash scripts/setup.sh
source .venv/bin/activate
python -m pip install -e ".[server,dev]"
python -m pytest tests/ -v -m "not live"
```

Cover fixes with regression tests using the synthetic bridge in `tests/fixtures.py`. `bash scripts/test.sh` runs the client subset. Live tests require `QMT_RPYC_LIVE=1` and a configured client profile. `QMT_RPYC_PROFILE` defaults to `default`. Report Windows and live QMT checks separately.

### Windows server

Source setup initializes `.env` and checks the local QMT bridge.

```bat
scripts\setup.bat
.venv\Scripts\qmt-rpyc-server.exe --config .env start
```

[Managed installs](docs/design/software-update.md) use `install.ps1` online or `install-server.bat` from the ZIP. [CI](.github/workflows/ci.yml) tests migration and rollback in `windows-install`.

## Coding style

- Use the simplest clear solution for current requirements. Extract shared logic when it repeats. Avoid speculative abstractions and premature optimization.
- Treat existing objects as immutable. Return a new object for each update.
- Organize modules by domain. Aim for 200–400 lines per file and keep files under 800 lines. Keep functions under 50 lines and use early returns to limit nesting to four levels.
- Validate user input, file contents and API responses at system boundaries. Use existing schemas and reject invalid data early with a clear error.
- Handle errors explicitly. Give users actionable messages and log diagnostic context on the server. Never silently discard errors.
- Use descriptive names. In Python, use `snake_case` for functions and variables, `PascalCase` for classes and `UPPER_SNAKE_CASE` for constants. Prefer `is`, `has`, `should` or `can` prefixes for booleans. In other languages, follow the language's naming conventions.
- Use named constants or configuration settings for thresholds, delays and limits.
- Preserve CRLF in `.bat` and `.cmd` files.

## Repository conventions

- Each instance is for one user on a trusted LAN. The [shared key](SECURITY.md) grants full access, including trading. Keep real keys, account IDs, certificates, local QMT paths and logs out of Git and release artifacts.
- Use both READMEs for quickstarts, [setup](docs/setup.md) and [usage](docs/usage.md) for walkthroughs, `docs/api/` for caller behavior and `CONTEXT.md` for terms. Keep decisions, tradeoffs and implementation in one `docs/design/` page per topic. Link to authoritative definitions of versions and schemas.
- Use one Conventional Commit per logical change. Explain changes and tests in PRs.
- Follow the [release checklist](docs/versioning.md#发布检查). Never reuse a published version or move a release tag.
