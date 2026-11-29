import sys, types, pathlib, tempfile, inspect, io as _io

sys.path.insert(0, '/workspace')
sys.path.insert(0, '/workspace/scratch')
import conftest_shim  # noqa: F401

pytest = types.ModuleType('pytest')


class _Raises:
    def __init__(self, exc, match=None):
        self.exc = exc; self.match = match; self.value = None
    def __enter__(self): return self
    def __exit__(self, et, ev, tb):
        if et is None or not issubclass(et, self.exc):
            raise AssertionError('did not raise %s' % self.exc)
        if self.match and self.match not in str(ev):
            raise AssertionError('no match %r in %r' % (self.match, ev))
        self.value = ev
        return True


def raises(exc, match=None):
    return _Raises(exc, match)


def parametrize(argnames, argvalues):
    if isinstance(argnames, (tuple, list)):
        names = [str(a).strip() for a in argnames]
    else:
        names = [a.strip() for a in argnames.split(',')]
    def deco(func):
        new = [dict(zip(names, v if isinstance(v, tuple) else (v,))) for v in argvalues]
        old = getattr(func, '_params', None)
        func._params = [{**a, **b} for a in old for b in new] if old else new
        return func
    return deco


class _Mark:
    parametrize = staticmethod(parametrize)
    @staticmethod
    def skip(*a, **k):
        def deco(f): f._skip = True; return f
        return deco
    @staticmethod
    def skipif(cond, reason=''):
        def deco(f):
            if cond: f._skip = True
            return f
        return deco


class _CapLog:
    def __init__(self): self.text = ''
    def at_level(self, *a, **k):
        import contextlib
        return contextlib.nullcontext()


class _CapSys:
    def __init__(self): self.out = ''; self.err = ''
    def readouterr(self):
        class R: pass
        r = R(); r.out = self.out; r.err = self.err
        self.out = ''; self.err = ''
        return r


class MonkeyPatch:
    def __init__(self): self._u = []
    def setattr(self, t, n=None, v=None):
        if n is None:
            # two-argument form: setattr(obj, name_value_map)
            for name, val in t.items():
                self.setattr(t.__self__ if hasattr(t, '__self__') else t, name, val)
            return
        if isinstance(t, str):
            mod, attr = t.rsplit('.', 1)
            import importlib
            t = importlib.import_module(mod); n = attr
        self._u.append((t, n, getattr(t, n))); setattr(t, n, v)
    def delattr(self, t, n, raising=True):
        if hasattr(t, n): self._u.append((t, n, getattr(t, n))); delattr(t, n)
    def undo(self):
        for t, n, old in reversed(self._u): setattr(t, n, old)
        self._u.clear()


pytest.raises = raises
pytest.mark = _Mark()
pytest.skip = lambda *a, **k: (_ for _ in ()).throw(_io.UnsupportedOperation('skip'))
sys.modules['pytest'] = pytest

# Make `from .datastore import datastore` work as a top-level for absolute importers
import importlib.util


def load(module_file, module_name, package=None):
    spec = importlib.util.spec_from_file_location(module_name, module_file)
    mod = importlib.util.module_from_spec(spec)
    if package:
        mod.__package__ = package
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


def run_file(file, package_name='tests'):
    name = package_name + '.' + pathlib.Path(file).stem
    try:
        mod = load(file, name, package_name)
    except Exception as e:  # noqa: BLE001
        print('IMPORT FAIL', file, repr(e))
        return 0, 0, 1
    passed = failed = skipped = 0
    fails = []
    for fname in sorted(dir(mod)):
        if not fname.startswith('test_'):
            continue
        func = getattr(mod, fname)
        if not callable(func) or getattr(func, '_skip', False):
            skipped += 1; continue
        params = getattr(func, '_params', [{}])
        sig = set(inspect.signature(func).parameters)
        for param in params:
            with tempfile.TemporaryDirectory() as tmp:
                kw = dict(param)
                if 'tmp_path' in sig: kw['tmp_path'] = pathlib.Path(tmp)
                if 'caplog' in sig: kw['caplog'] = _CapLog()
                if 'capsys' in sig: kw['capsys'] = _CapSys()
                if 'monkeypatch' in sig: kw['monkeypatch'] = MonkeyPatch()
                try:
                    func(**kw); passed += 1
                except _io.UnsupportedOperation:
                    skipped += 1
                except Exception as e:  # noqa: BLE001
                    failed += 1; fails.append((fname, param, repr(e)))
    for f in fails:
        print('FAIL', *f)
    return passed, failed, skipped


if __name__ == '__main__':
    tp = 0; tf = 0; ts = 0
    for f in sys.argv[1:]:
        p, fl, sk = run_file(f)
        tp += p; tf += fl; ts += sk
        print(pathlib.Path(f).name, 'pass', p, 'fail', fl, 'skip', sk)
    print('TOTAL pass', tp, 'fail', tf, 'skip', ts)
    sys.exit(1 if tf else 0)
