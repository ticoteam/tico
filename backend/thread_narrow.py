# pyright: strict
"""None narrowings for the code split out of threads.py (M-3b), which reads threads and hubdb with their real types.

Where the old code read a value that a threads or hubdb read may not find (a row subscripted, a `.get` called on it),
the type checker now reports the None case. These helpers say "the value is here" to the type checker and, when it is
None after all, raise exactly what the old bare read raised, at the same point: no behaviour changes, and no
diagnostic is hidden behind an untyped accessor.
"""


def got[V](value: V | None) -> V:
    """`value` where the code subscripts it; None raises the TypeError `None[...]` raised."""
    if value is None:
        raise TypeError("'NoneType' object is not subscriptable")
    return value


def has[V](value: V | None, attr: str) -> V:
    """`value` where the code reads `.<attr>` on it; None raises the AttributeError reading it on None raised."""
    if value is None:
        raise AttributeError(f"'NoneType' object has no attribute '{attr}'", name=attr, obj=None)
    return value
