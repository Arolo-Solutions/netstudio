# Contributing to NetStudio

Bug reports, fixes and ideas are welcome. Open an issue first for anything larger than a small
fix, so that we can agree on the approach before you write the code.

## How changes reach this repository

This repository is published from the internal repository of Arolo Solutions at each release. A
pull request accepted here is applied to the internal repository by a maintainer, keeping you as
its author, and comes back in the next release. The pull request is then closed with a link to
that release.

## Licensing of contributions

NetStudio is licensed under the Apache License 2.0. By opening a pull request you agree that your
contribution is licensed under the same license (its section 5), and you confirm that you have
the right to submit it. That license also lets Arolo Solutions ship the contribution in
commercial products built on NetStudio.

## Development setup

Requirements: Python 3.14 and [uv](https://docs.astral.sh/uv/), Docker with the Compose plugin,
Go 1.26 for the daemon, Node.js for the JavaScript tests.

```sh
cp .env.example .env     # dev values; DEV_SLOT picks the ports (several clones side by side)
uv sync
make up                  # PostgreSQL and Redis of the slot, in Docker
make migrate
make manage cmd="seed_demo"   # demo users, hosts and labs (DEBUG only)
make run                 # http://127.0.0.1:8000 (port 800<slot>)
make worker              # Celery worker and beat, in another terminal
```

`make help` lists every target. Add Python dependencies with `uv add`, never `pip`.

Labs only start on a real lab host: run the daemon on a Linux machine with Docker (administrator
guide, section 4). NetStudio Core takes one host and `seed_demo` uses that place: to add your own
machine, start from an empty database, without `seed_demo`. The tests use a fake daemon and need none.

## Checks

Run the checks of what you changed before you open the pull request:

| Change | Command |
|---|---|
| Any | `make lint` |
| Python | `make test app=apps.<app>` for each app touched |
| A model | `make migrations-check` |
| The daemon API or `tests/contract/` | `make contract` |
| `daemon/` | `make daemon-test` |
| `static/js/` | `make js-test` |
| Shell scripts | `make shellcheck` |

`make check` runs them all. The CI runs the checks on every pull request.

## Conventions

- Commit messages: [Conventional Commits](https://www.conventionalcommits.org) with a scope,
  for example `fix(labs): keep the node order on save`.
- One change per pull request, with tests for the behavior it adds or fixes.
- Code, comments, documentation and commit messages in English.
- A change visible to users or administrators updates `guides/` in the same pull request.
- Third-party front-end files go in `static/` unchanged, with a line in `static/VENDORED.md`.
