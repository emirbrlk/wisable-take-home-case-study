#!/usr/bin/env python3
"""Convenience entrypoint:  python run_demo.py

Equivalent to `python -m deal_room.cli`. Runs offline (mock) by default; set
GEMINI_API_KEY to exercise the live Gemini path.
"""

from deal_room.cli import main

if __name__ == "__main__":
    main()
