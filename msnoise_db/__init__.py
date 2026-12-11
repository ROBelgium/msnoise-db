from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("msnoisedb")
except PackageNotFoundError:  # running from a source tree, not installed
    __version__ = "unknown"
