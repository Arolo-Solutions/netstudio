#!/usr/bin/env python
"""Django command-line utility. Run it through `make manage` so that `.env` is loaded."""

import os
import sys


def main() -> None:
    """Run the Django management command given on the command line."""
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    from django.core.management import execute_from_command_line

    execute_from_command_line(sys.argv)


if __name__ == "__main__":
    main()
