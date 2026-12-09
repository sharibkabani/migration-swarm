use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;
use pyo3::types::PySet;

// One shared Python set: tests and callers add to it and shout() must see the change.
static UNCOUNTABLES: PyOnceLock<Py<PySet>> = PyOnceLock::new();

#[pyfunction]
#[pyo3(signature = (word, times=1))]
pub fn shout(py: Python<'_>, word: &str, times: usize) -> PyResult<String> {
    let set = UNCOUNTABLES
        .get(py)
        .ok_or_else(|| pyo3::exceptions::PyRuntimeError::new_err("pkg.text is not initialized"))?
        .bind(py);
    if set.contains(word.to_lowercase())? {
        return Ok(word.to_string());
    }
    Ok(vec![word.to_uppercase(); times].join(" "))
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    let py = m.py();
    let set = PySet::new(py, ["fish", "sheep"])?;
    let _ = UNCOUNTABLES.set(py, set.clone().unbind());
    m.add("UNCOUNTABLES", set)?;
    m.add_function(wrap_pyfunction!(shout, m)?)?;
    Ok(())
}
