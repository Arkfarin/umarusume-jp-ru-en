#!/usr/bin/env python3

import sys

from localization_builder.build import main
from localization_builder.common import BuildError

if __name__ == "__main__":
    try:
        sys.exit(main())
    except BuildError as error:
        print(f"ERROR: {error}", file=sys.stderr, flush=True)
        sys.exit(1)
