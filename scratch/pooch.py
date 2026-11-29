# Minimal pooch stand-in: imports succeed; network fetches raise clearly.
import types as _types


def cache_location(*a, **k):
    import os, tempfile
    return os.path.join(tempfile.gettempdir(), 'fake_pooch_cache')


def file_digest(*a, **k):  # pragma: no cover
    raise RuntimeError('fake pooch: file_digest unavailable')


class Pooch:
    def __init__(self, *a, **k):
        self.registry = {}
    def fetch(self, *a, **k):
        raise RuntimeError('fake pooch: network fetch disabled in offline test')


_utils = _types.ModuleType('pooch.utils')
_utils.os_cache = cache_location
utils = _utils

_utils.cache_location = cache_location
