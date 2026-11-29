import sys, types
pytest = types.ModuleType('pytest')
class _Raises:
    def __init__(self, exc): self.exc=exc; self.value=None
    def __enter__(self): return self
    def __exit__(self, et, ev, tb):
        if et is None or not issubclass(et, self.exc):
            raise AssertionError('did not raise %s' % self.exc)
        self.value=ev; return True
def raises(exc): return _Raises(exc)
def parametrize(argnames, argvalues):
    names=[str(a).strip() for a in argnames] if isinstance(argnames,(tuple,list)) else [a.strip() for a in argnames.split(',')]
    def deco(func):
        func._params=[dict(zip(names, v if isinstance(v,tuple) else (v,))) for v in argvalues]
        return func
    return deco
class Mark: parametrize=staticmethod(parametrize)
pytest.raises=raises; pytest.mark=Mark()
sys.modules['pytest']=pytest
