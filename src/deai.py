#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""deai-trace 启动器。用法：python deai.py <子命令> ..."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from deaitrace.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
