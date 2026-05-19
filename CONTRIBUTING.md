# Contributing to pp-mcp

Thanks for taking the time to contribute!

## How to contribute

1. **Open an issue first** for any non-trivial change. It saves both sides
   time and avoids duplicate work.
2. **Fork and branch** from `main`. Keep PRs focused — one concern per PR.
3. **Run the tests** before opening the PR:
   ```bash
   PP_FILE=/path/to/your.portfolio.xml python -m unittest tests.test_loader
   ```
   If your change affects loader behaviour, add a regression test against
   a representative fixture (or describe how to reproduce with a real file).
4. **Stay within the read-only scope.** This project intentionally never
   writes to portfolio files. Features that would require writing belong
   in a separate companion project.

## Code style

- Python 3.10+ idioms are fine.
- Type hints on public APIs; concise docstrings explaining the *why*, not
  the *what*.
- Keep `lxml` calls localized — most of the codebase should not need to
  know about XStream or reference resolution.

## Licensing of contributions

By submitting a pull request, you agree that your contribution will be
licensed under the **Apache License, Version 2.0** (the same license as
the rest of the project). You retain copyright on your contribution; you
are simply granting the project (and its users) the rights described in
the Apache 2.0 license.

If your employer has rights to your work, please make sure they're okay
with this before contributing.

## Reporting issues

Please include, at minimum:

- Python version (`python --version`)
- pp-mcp version (`pip show pp-mcp`)
- Portfolio Performance file version (the `<version>` element near the
  top of your XML — usually a number like 69)
- A minimal example of the behaviour you saw versus expected

Never paste a real portfolio file or financial data in an issue — strip
or anonymize before sharing.
