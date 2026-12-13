# Contributing

Issues and pull requests are welcome. vviewport has been tested against one console so far, so a report from another
setup is the most useful thing you can send, even when everything worked.

## Reports

- Open an issue with one of the forms. "It works on my setup" is for results from other consoles, boards and cameras.
  "Something does not work" asks for the step of the [test plan](test-plan.md) that failed.
- Report a security problem through the [security policy](SECURITY.md), not in an issue.

## Pull requests

- For a small fix, open the pull request. For a larger change, open an issue first, so we agree on the shape before you
  write it.
- Run the tests: `uv pip install -e ".[test]"`, then `python3 -m pytest`. [Development](development.md) says what each
  file does, and [tests/README.md](../tests/README.md) says what each test needs.
- A change to the Pi player (`player/` or `vviewport/piscreen.py`) also needs the Pi screen tests. On a Mac or Linux
  computer with Lima, run `tests/pi-chips/lima.sh`.
- Say in the pull request what you ran it on: the console, the Pi or Mac, and the cameras.
- Update `docs/` when the behaviour or the setup changes.

## License

vviewport is under the Apache License 2.0. Unless you say otherwise, section 5 of the license puts what you contribute
under the same license, so there is no separate agreement to sign. Three files in `tests/pi-chips/` are GPL-2.0, and
changes to them stay GPL-2.0. [NOTICE](../NOTICE) says which files.

Everyone who takes part follows the [code of conduct](CODE_OF_CONDUCT.md).
