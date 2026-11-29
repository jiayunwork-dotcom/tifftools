# pooch exposes pooch.utils.os_cache in datastore.py
import pooch, types
u = types.ModuleType('pooch.utils')
u.os_cache = pooch.cache_location
pooch.utils = u
