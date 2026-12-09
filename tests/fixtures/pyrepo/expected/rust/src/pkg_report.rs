use pyo3::prelude::*;

#[pyfunction]
pub fn summary<'py>(py: Python<'py>, word: &str, score: Bound<'py, PyAny>) -> PyResult<String> {
    let low = 0i64.into_pyobject(py)?.into_any();
    let high = 10i64.into_pyobject(py)?.into_any();
    let c = crate::pkg_calc::clamp(py, score, low, high)?;
    Ok(format!("{}: {}", crate::pkg_text::shout(py, word, 1)?, c.str()?))
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(summary, m)?)?;
    Ok(())
}
