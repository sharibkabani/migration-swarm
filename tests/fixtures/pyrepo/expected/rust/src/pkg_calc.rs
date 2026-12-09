use pyo3::prelude::*;

/// max(low, min(value, high)) with Python's comparisons, so any ordered type works as before.
#[pyfunction]
pub fn clamp<'py>(
    py: Python<'py>,
    value: Bound<'py, PyAny>,
    low: Bound<'py, PyAny>,
    high: Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    if low.gt(&high)? {
        let cls = PyModule::import(py, "pkg.calc")?.getattr("ClampError")?;
        let msg = format!("empty range {}..{}", low.str()?, high.str()?);
        return Err(PyErr::from_value(cls.call1((msg,))?));
    }
    let m = if high.lt(&value)? { high } else { value };
    Ok(if m.gt(&low)? { m } else { low })
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(clamp, m)?)?;
    Ok(())
}
