# Contributing to any_to_any.py

First of all, thank you for considering contributing to `any_to_any.py`!<br>
Every contribution is appreciated, be it a bug fix, a new feature, an improvement, a documentation update, or a syntax fix.<br><br>
**This guide explains how to get started and submit changes.**

## What You Can Contribute

- **Bug fixes:** Fix conversion errors, unexpected behavior, or compatibility issues
- **New features:** Add supported formats, codecs, conversion options, or functionality
- **Improvements:** Improve performance, reliability, usability, or code quality
- **Interfaces:** Improve the CLI, GUI, web interface, or REST API
- **Documentation:** Clarify instructions, add examples, or correct inaccuracies
- **Translations:** Improve or extend the project's language support

## Getting Started

1. Fork the repository, then clone your own fork:
```bash
git clone https://github.com/<your-username>/any_to_any.py.git
cd any_to_any.py
```

2. Make sure you have `Python 3.10+` and `ffmpeg` installed and available on your system.
3. Install the main dependencies:
```bash
pip install -r requirements.txt
```

4. If you're working on the GUI, install its additional dependencies:
```bash
pip install -r requirements_gui.txt
```

5. Create a branch for your changes:
```bash
git checkout -b descriptive-branch-name
```

For additional setup instructions and interface-specific requirements, see the [README](./README.md).

## Making Changes

- **Keep changes focused.** Please prefer small, self-contained changes over unrelated modifications
- **Follow existing conventions.** Keep the code consistent with the surrounding implementation and project structure
- **Consider all interfaces.** When changing shared functionality, consider its impact on the CLI, GUI, web interface, and REST API, as applicable
- **Handle errors gracefully.** Invalid inputs, unsupported formats, and missing dependencies should produce useful error messages
- **Preserve compatibility.** Avoid breaking existing behavior unless the change explicitly requires it
- **Update documentation.** If a change affects functionality, options, dependencies, or usage, update the relevant documentation

## Testing

The project includes a `tests/` directory. Please add or update tests alongside your changes.

Before submitting a pull request:
- Run the relevant tests and verify that they **pass**
- Test affected functionality with representative input files
- Check edge cases, invalid inputs, and error handling where applicable
- For changes affecting shared functionality, check the relevant interfaces
- For media-processing changes, verify that the generated output is valid and behaves as expected

Use temporary test files and directories.<br>
**Never** rely on personal media files or modify existing user data during testing.

## Submitting a Pull Request

1. Commit your changes with clear, descriptive commit messages
2. Push your branch to your fork
3. Open a pull request against the main branch of this repository

**A good pull request should:**
- Clearly explain **what** you changed and **why**
- Reference any related issue (if possible)
- Describe how you tested your changes
- Include relevant screenshots or examples when changing the GUI or web interface
- Include tests and documentation updates where appropriate

Keep pull requests focused and avoid including unrelated changes, generated files, build artifacts, or personal configuration.<br>
Please be responsive to review feedback and be prepared to explain your implementation.

## Reporting Bugs and Suggesting Features

Before opening an issue, **check whether it has already been reported.**

When reporting a bug, include:
- Your operating system and version
- Your `Python` and `ffmpeg` versions
- The relevant interface (CLI, GUI, web, or API)
- The command, input format, and conversion options involved
- Clear steps to reproduce the problem
- The expected and actual behavior
- Relevant error messages or logs

For feature requests, explain the problem you're trying to solve, the proposed behavior, and why it would be useful.

Open an issue.

For security vulnerabilities, please follow the instructions in [SECURITY.md](./SECURITY.md) rather than reporting them publicly.

## Community Guidelines

Please be respectful, constructive, and considerate when interacting with other contributors.<br>
By participating, you agree to follow the project's [Code of Conduct.](./CODE_OF_CONDUCT.md)<br>
Contributions are subject to the project's AGPL-3.0 license.<br>
<br>
<br>
**Thank you for helping make any_to_any.py better!**
