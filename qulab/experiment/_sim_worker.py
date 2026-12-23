"""Finite subprocess entry point for the built-in, offline simulation queue."""

import sys

from .demo import synthetic_lab
from .worker import TaskWorker


if __name__ == "__main__":
    TaskWorker(synthetic_lab(sys.argv[1]), "sim").drain()
