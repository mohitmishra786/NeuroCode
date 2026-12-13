"""
NeuroCode File Watcher Package.

File system monitoring for incremental updates.
Requires Python 3.11+.
"""

from watcher.debouncer import Debouncer
from watcher.file_watcher import FileWatcher

__all__ = ["FileWatcher", "Debouncer"]
