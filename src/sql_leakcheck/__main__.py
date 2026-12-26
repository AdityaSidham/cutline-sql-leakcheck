"""Allow ``python -m sql_leakcheck``."""

import sys

from .cli import main

sys.exit(main())
