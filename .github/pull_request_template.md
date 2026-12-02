<!--
Thanks for contributing! Keep this description short and concrete.
A reviewer should understand the change and how you checked it without reading the diff first.
-->

## What and why

<!-- What does this change do, and what problem does it solve? -->
<!-- If it closes an issue, write: Fixes #123 -->

## Type of change

- [ ] Bug fix
- [ ] New feature
- [ ] Breaking change (existing commands, flags, REST API or output behaviour changes)
- [ ] Documentation
- [ ] Translation
- [ ] Refactor or internal cleanup

<!-- If this is a breaking change, state here what users have to change. -->

## How I verified it

<!--
The exact commands or steps you ran and what you observed.
For conversions, name the input format and confirm the output is valid.
Example:
  python any_to_any.py -i tests/data/sample.mp4 -f mp3
  → MP3 written next to input, duration and audio match the source
-->

## Interfaces affected

- [ ] Command line
- [ ] GUI
- [ ] Web interface
- [ ] REST API / webhooks
- [ ] Docker image or Compose setup
- [ ] None (docs, tests or translations only)

## Screenshots

<!-- GUI or web interface changes only. Delete this section otherwise. -->

## Checklist

- [ ] This pull request covers one topic and contains no unrelated changes.
- [ ] I added or updated tests in `tests/` for the behaviour I changed.
- [ ] I updated the relevant documentation (README, `--help` text, docstrings).
- [ ] Where I changed user-facing text, I updated `utils/languages/english.py` and any translations I could.
- [ ] I did not include generated files, build artifacts or personal configuration.
