import importlib.util
import pathlib
import sys
import tempfile
import types
sys.path.insert(0, '/workspace')
sys.path.insert(0, '/workspace/scratch')
import conftest_shim  # noqa: F401

# Minimal pytest shim
pytest = types.ModuleType('pytest')


class _Raises:
    def __init__(self, exc):
        self.exc = exc
        self.value = None

    def __enter__(self):
        return self

    def __exit__(self, etype, evalue, tb):
        if etype is None or not issubclass(etype, self.exc):
            raise AssertionError('did not raise %s' % self.exc)
        self.value = evalue
        return True


def raises(exc):
    return _Raises(exc)


def parametrize(argnames, argvalues):
    if isinstance(argnames, (tuple, list)):
        names = [str(a).strip() for a in argnames]
    else:
        names = [a.strip() for a in argnames.split(',')]

    def decorator(func):
        new_sets = [dict(zip(names, vals if isinstance(vals, tuple) else (vals,)))
                    for vals in argvalues]
        existing = getattr(func, '_params', None)
        if not existing:
            func._params = new_sets
        else:
            func._params = [{**old, **new} for old in existing for new in new_sets]
        return func
    return decorator


def mark_skip(*a, **k):
    def deco(f):
        f._skip = True
        return f
    return deco


class Mark:
    parametrize = staticmethod(parametrize)


pytest.raises = raises
pytest.mark = Mark()
pytest.TifftoolsError = None
sys.modules['pytest'] = pytest


class MonkeyPatch:
    def __init__(self):
        self._undo = []

    def setattr(self, target, name, value):
        old = getattr(target, name)
        self._undo.append((target, name, old))
        setattr(target, name, value)

    def undo(self):
        for target, name, old in reversed(self._undo):
            setattr(target, name, old)
        self._undo.clear()


spec = importlib.util.spec_from_file_location(
    'test_endian_swap', '/workspace/tests/test_endian_swap.py')
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

passed = failed = 0
failures = []
for name in sorted(dir(mod)):
    if not name.startswith('test_'):
        continue
    func = getattr(mod, name)
    params = getattr(func, '_params', [{}])
    for i, param in enumerate(params):
        with tempfile.TemporaryDirectory() as tmp:
            mp = MonkeyPatch()
            kwargs = dict(param)
            sig = func.__code__.co_varnames[:func.__code__.co_argcount]
            if 'tmp_path' in sig:
                kwargs['tmp_path'] = pathlib.Path(tmp)
            if 'monkeypatch' in sig:
                kwargs['monkeypatch'] = mp
            try:
                func(**kwargs)
                passed += 1
            except Exception as exc:  # noqa: BLE001
                failed += 1
                failures.append((name, param, repr(exc)))
            finally:
                mp.undo()

print('PASSED', passed, 'FAILED', failed)
for name, param, err in failures:
    print('FAIL', name, param, err)
sys.exit(1 if failures else 0)
