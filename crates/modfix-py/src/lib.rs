use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

#[pyfunction]
fn parse_ini_cst_json(source: &str) -> PyResult<String> {
    let doc = modfix_cst::parse_lossless(source);
    serde_json::to_string(&doc).map_err(|e| PyValueError::new_err(e.to_string()))
}

#[pyfunction]
fn inspect_dds_json(data: &[u8]) -> PyResult<String> {
    let report = modfix_dds::inspect_dds_bytes(data);
    serde_json::to_string(&report).map_err(|e| PyValueError::new_err(e.to_string()))
}

#[pyfunction]
fn inspect_stride_json(data: &[u8], stride: usize) -> PyResult<String> {
    let report = modfix_binary::inspect_stride_alignment(data, stride);
    serde_json::to_string(&report).map_err(|e| PyValueError::new_err(e.to_string()))
}

#[pyfunction]
fn inspect_efmi_shapekeys_json(
    batch_configs: &[u8],
    vertex_ids: &[u8],
    vertex_offsets: &[u8],
) -> PyResult<String> {
    let report = modfix_binary::inspect_efmi_shapekeys(batch_configs, vertex_ids, vertex_offsets);
    serde_json::to_string(&report).map_err(|e| PyValueError::new_err(e.to_string()))
}

#[pymodule]
fn _modfix_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(parse_ini_cst_json, m)?)?;
    m.add_function(wrap_pyfunction!(inspect_dds_json, m)?)?;
    m.add_function(wrap_pyfunction!(inspect_stride_json, m)?)?;
    m.add_function(wrap_pyfunction!(inspect_efmi_shapekeys_json, m)?)?;
    Ok(())
}
