//! Python standard-library behavior the engine's text analyzers depend on: `re` patterns, `str`
//! methods, `posixpath`, `json.loads`, `tomllib.loads`, `math.fsum`, an `http.client` GET, and the `gzip` and `tarfile` writers
//! backups use (over the system zlib), each with Python's exact results.

pub mod casefold;
pub mod category;
pub mod decimal;
pub mod gzip;
pub mod http_client;
pub mod json;
pub mod modes;
pub mod path;
pub mod printable;
pub mod random;
pub mod re;
pub mod statistics;
pub mod tables;
pub mod tarfile;
pub mod tarfile_write;
pub mod text;
pub mod toml;

/// `math.fsum`, ported from CPython's `math_fsum` (Shewchuk's algorithm with half-even correction).
/// `Err` carries the message of the OverflowError Python raises on intermediate overflow.
pub fn fsum(items: impl IntoIterator<Item = f64>) -> Result<f64, &'static str> {
    let mut p: Vec<f64> = Vec::new();
    let (mut special_sum, mut inf_sum) = (0.0f64, 0.0f64);
    for mut x in items {
        let xsave = x;
        let mut i = 0;
        for j in 0..p.len() {
            let mut y = p[j];
            if x.abs() < y.abs() {
                std::mem::swap(&mut x, &mut y);
            }
            let hi = x + y;
            let yr = hi - x;
            let lo = y - yr;
            if lo != 0.0 {
                p[i] = lo;
                i += 1;
            }
            x = hi;
        }
        p.truncate(i);
        if x != 0.0 {
            if !x.is_finite() {
                if xsave.is_finite() {
                    return Err("intermediate overflow in fsum");
                }
                if xsave.is_infinite() {
                    inf_sum += xsave;
                }
                special_sum += xsave;
                p.clear();
            } else {
                p.push(x);
            }
        }
    }
    if special_sum != 0.0 {
        if inf_sum.is_nan() {
            return Err("-inf + inf in fsum");
        }
        return Ok(special_sum);
    }
    let mut hi = 0.0;
    let mut n = p.len();
    if n > 0 {
        n -= 1;
        hi = p[n];
        let mut lo = 0.0;
        while n > 0 {
            let x = hi;
            n -= 1;
            let y = p[n];
            hi = x + y;
            let yr = hi - x;
            lo = y - yr;
            if lo != 0.0 {
                break;
            }
        }
        if n > 0 && ((lo < 0.0 && p[n - 1] < 0.0) || (lo > 0.0 && p[n - 1] > 0.0)) {
            let y = lo * 2.0;
            let x = hi + y;
            let yr = x - hi;
            if y == yr {
                hi = x;
            }
        }
    }
    Ok(hi)
}

/// A file map from a recorded vector: values are text, other JSON, or
/// `{"repeat", "times", "prefix", "suffix"}` for a large text; `"*count": n` adds n empty files. Its
/// users are tests that land with their groups (engine-rs/LANDING.md).
#[cfg(test)]
#[allow(dead_code)]
pub(crate) fn vector_files(spec: &serde_json::Value) -> serde_json::Map<String, serde_json::Value> {
    use serde_json::Value;
    let mut files = serde_json::Map::new();
    for (path, value) in spec.as_object().unwrap() {
        if path == "*count" {
            for i in 0..value.as_u64().unwrap() {
                files.insert(i.to_string(), Value::from(""));
            }
        } else if let Some(r) = value.as_object() {
            let text = format!(
                "{}{}{}",
                r["prefix"].as_str().unwrap(),
                r["repeat"]
                    .as_str()
                    .unwrap()
                    .repeat(r["times"].as_u64().unwrap() as usize),
                r["suffix"].as_str().unwrap()
            );
            files.insert(path.clone(), Value::from(text));
        } else {
            files.insert(path.clone(), value.clone());
        }
    }
    files
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn fsum_is_exact() {
        assert_eq!(fsum([0.1; 10]), Ok(1.0));
        assert_eq!(
            fsum([1e100, 1.0, -1e100, 1e-100, 1e50, -1.0, -1e50]),
            Ok(1e-100)
        );
        assert_eq!(fsum([1e308, 1e308]), Err("intermediate overflow in fsum"));
        assert_eq!(fsum([]), Ok(0.0));
    }
}
