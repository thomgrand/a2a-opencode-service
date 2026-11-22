"""Root pytest configuration.

The coverage gate (``fail_under`` in [tool.coverage.report]) belongs to the
default suite. The ``live`` and ``e2e`` layers drive a slice of the code
only, so the gate is turned off for them.
"""

import re

#: The layers the coverage gate does not belong to.
_OPT_IN_LAYERS = ("live", "e2e")


def _selects_an_opt_in_layer(selection: str) -> bool:
    """Whether a marker expression asks for the live or the e2e layer.

    ``not live and not e2e`` (the default) asks for neither, ``live`` and
    ``live or e2e`` ask for one. A negated group (``not (live or e2e)``)
    excludes both.
    """
    # What a negated group excludes is not selected.
    without_groups = re.sub(r"not\s*\([^)]*\)", " ", selection)
    for layer in _OPT_IN_LAYERS:
        # An excluded layer ("not live") is not selected.
        if re.search(rf"(?<!not )\b{layer}\b", without_groups):
            return True
    return False


def pytest_configure(config) -> None:
    """Turn the coverage gate off when a run selects the opt-in layers."""
    selection = config.getoption("-m", "") or ""
    if not _selects_an_opt_in_layer(selection):
        return
    # pytest-cov keeps its options in ``known_args_namespace`` and reads
    # ``no_cov`` at session start - that is the switch to pull. The option
    # ``config.option`` is a different namespace and has no effect here.
    namespace = getattr(config, "known_args_namespace", None)
    if namespace is not None:
        namespace.no_cov = True
