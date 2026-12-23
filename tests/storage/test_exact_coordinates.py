"""Regression for sub-10 ns coordinate loss and approximate pattern detection."""

import numpy as np
import pytest

from qulab.storage import LocalStorage


@pytest.mark.parametrize(
    "values",
    [
        np.array([0.0, 2e-9, 4e-9, 6e-9]),
        np.array([0.0, 2e-9, 4.01e-9, 6e-9]),
        np.array([0.0, -0.0]),
        np.linspace(-1.0, 1.0, 101),
        np.asarray([1.0, 1.0 + 1e-12, 1.0]),
        np.arange(6).reshape(2, 3),
        np.logspace(1, 3, 100),
        np.array([1 + 3j, 1 + 4j]),
        np.full(3, np.iinfo(np.uint64).max, dtype=np.uint64),
        np.array([-np.finfo("d").max, np.finfo("d").max]),
    ],
)
def test_exact_coordinates_after_reopening(tmp_path, values):
    """Check both full reload and indexed reads without a floating tolerance."""
    ref = LocalStorage(tmp_path).create_dataset("axis_check", {})
    ref.get().set_array("axis", values)
    array = LocalStorage(tmp_path).get_dataset(ref.id).get_array("axis")
    actual = array.toarray()
    assert (actual.shape, actual.dtype) == (values.shape, values.dtype)
    assert actual.tobytes() == values.tobytes()
    assert array[:].tobytes() == values.tobytes()
    assert array[-1].tobytes() == values[-1].tobytes()
    assert array[::-1].tobytes() == values[::-1].tobytes()
