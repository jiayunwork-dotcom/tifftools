import importlib.metadata
_orig = importlib.metadata.version
def _version(name):
    if name == 'tifftools':
        return '0.0.0-test'
    return _orig(name)
importlib.metadata.version = _version
