//! `statistics.pstdev` and `statistics.stdev` as CPython 3.14 computes them: exact sums over rationals (`_ss`), then the
//! correctly rounded square root of the mean square deviation (`_float_sqrt_of_frac`). The result
//! is always a float, as Python's for int and float data.
//!
//! num-bigint: exact sums of squares of floats need integers of thousands of bits.

use crate::py::Num;
use mw_store::Error;
use num_bigint::{BigInt, BigUint};
use serde_json::Value;

/// `x` as `mantissa * 2**exponent` with an integer mantissa.
fn exact(n: Num) -> (BigInt, i64) {
    match n {
        Num::Int(i) => (BigInt::from(i), 0),
        Num::Float(f) => {
            let bits = f.to_bits();
            let exp = ((bits >> 52) & 0x7ff) as i64;
            let frac = bits & ((1 << 52) - 1);
            let (mantissa, exponent) = if exp == 0 {
                (frac, -1074)
            } else {
                (frac | (1 << 52), exp - 1075)
            };
            let m = BigInt::from(mantissa);
            (if f.is_sign_negative() { -m } else { m }, exponent)
        }
    }
}

/// `statistics.pstdev(values)`: StatisticsError when empty, TypeError for a non-number.
pub fn pstdev(values: &[Value]) -> Result<Value, Error> {
    deviation(values, false)
}

/// `statistics.stdev(values)`: the sample standard deviation, StatisticsError for fewer than two
/// values.
pub fn stdev(values: &[Value]) -> Result<Value, Error> {
    deviation(values, true)
}

/// The square root of the population (`sample` false) or sample variance.
fn deviation(values: &[Value], sample: bool) -> Result<Value, Error> {
    let mut parts = Vec::with_capacity(values.len());
    for v in values {
        let n = Num::of(v)?;
        if let Num::Float(f) = n
            && !f.is_finite()
        {
            return Err(Error::raised("ValueError"));
        }
        parts.push(exact(n));
    }
    if parts.len() < if sample { 2 } else { 1 } {
        return Err(Error::raised("StatisticsError"));
    }
    // A common denominator 2**d: every value is X / 2**d with an integer X.
    let d = parts.iter().map(|(_, e)| -e).max().unwrap_or(0).max(0);
    let (mut s1, mut s2) = (BigInt::from(0), BigInt::from(0));
    for (m, e) in &parts {
        let x: BigInt = m << ((e + d) as u64);
        s2 += &x * &x;
        s1 += x;
    }
    let count = BigInt::from(parts.len());
    // pstdev: mss = (n * sum(X**2) - sum(X)**2) / (n**2 * 4**d), exactly; stdev divides the
    // same sum of squared deviations by n - 1 instead of n.
    let num = (&count * s2 - &s1 * &s1).to_biguint().unwrap_or_default();
    let divisor = if sample { &count - 1 } else { count.clone() };
    let den = (&count * &divisor).to_biguint().unwrap_or_default() << ((2 * d) as u64);
    let f = float_sqrt_of_frac(&num, &den)?;
    serde_json::Number::from_f64(f)
        .map(Value::Number)
        .ok_or_else(|| Error::raised("OverflowError"))
}

/// `_integer_sqrt_of_frac_rto(n, m)`: the square root of n/m rounded to an integer, round to odd.
fn rto(n: &BigUint, m: &BigUint) -> BigUint {
    let a = (n / m).sqrt();
    let inexact = &a * &a * m != *n;
    if inexact { a | BigUint::from(1u8) } else { a }
}

/// `_float_sqrt_of_frac(n, m)`.
fn float_sqrt_of_frac(n: &BigUint, m: &BigUint) -> Result<f64, Error> {
    const WIDTH: i64 = 2 * 53 + 3;
    let q = (n.bits() as i64 - m.bits() as i64 - WIDTH).div_euclid(2);
    if q >= 0 {
        let numerator = rto(n, &(m << (2 * q as u64))) << (q as u64);
        ratio_pow2(&numerator, 0)
    } else {
        let numerator = rto(&(n << (-2 * q) as u64), m);
        ratio_pow2(&numerator, -q as u64)
    }
}

/// `num / 2**k` correctly rounded (ties to even), as Python's int true division.
fn ratio_pow2(num: &BigUint, k: u64) -> Result<f64, Error> {
    let bits = num.bits() as i64;
    if bits == 0 {
        return Ok(0.0);
    }
    let k = k as i64;
    // The exponent of the last kept bit: 53 significant bits, never below the subnormal unit.
    let lsb = (bits - k - 53).max(-1074);
    let shift = lsb + k;
    let mut mantissa: u64;
    if shift <= 0 {
        mantissa = u64::try_from(num << ((-shift) as u64)).unwrap_or(u64::MAX);
    } else {
        let kept: BigUint = num >> (shift as u64);
        mantissa = u64::try_from(&kept).unwrap_or(u64::MAX);
        let rest: BigUint = num - (&kept << (shift as u64));
        let half = BigUint::from(1u8) << ((shift - 1) as u64);
        if rest > half || (rest == half && mantissa & 1 == 1) {
            mantissa += 1;
        }
    }
    if lsb + 64 - i64::from(mantissa.leading_zeros()) > 1024 {
        return Err(Error::raised("OverflowError"));
    }
    Ok(ldexp(mantissa as f64, lsb))
}

/// `mantissa * 2**e`, exact for a representable result.
fn ldexp(mut x: f64, mut e: i64) -> f64 {
    while e > 1000 {
        x *= 2f64.powi(1000);
        e -= 1000;
    }
    while e < -1000 {
        x *= 2f64.powi(-1000);
        e += 1000;
    }
    x * 2f64.powi(e as i32)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn matches_python_pstdev() {
        // Recorded with Python 3.14: statistics.pstdev(...) and repr of the result.
        let cases: &[(Value, &str)] = &[
            (
                json!([1.5, 2.5, 2.5, 2.75, 3.25, 4.75]),
                "0.986893273527251",
            ),
            (json!([1, 2, 3, 4]), "1.118033988749895"),
            (json!([5]), "0.0"),
            (json!([0.1, 0.2, 0.3]), "0.0816496580927726"),
            (json!([1e-300, 3e-300]), "1.0000000000000002e-300"),
            (
                json!([12.25, 11.5, 30.125, 9.0, 10.75, 10.0, 15.5]),
                "6.792430886430775",
            ),
            (json!([1, 2.5, true]), "0.7071067811865476"),
            (json!([1e300, -1e300]), "1e+300"),
            (json!([5e-324, 1e-323, 0.0]), "5e-324"),
            (json!([8e-323, 0.0]), "4e-323"),
        ];
        for (values, want) in cases {
            let got = pstdev(values.as_array().unwrap()).unwrap();
            assert_eq!(crate::py::repr(&got), *want, "{values}");
        }
        assert_eq!(
            pstdev(&[]).unwrap_err().exception.as_deref(),
            Some("StatisticsError")
        );
        // Recorded with Python 3.14: statistics.stdev(...).
        let cases: &[(Value, &str)] = &[
            (
                json!([1.5, 2.5, 2.5, 2.75, 3.25, 4.75]),
                "1.0810874155219827",
            ),
            (json!([1, 2, 3, 4]), "1.2909944487358056"),
            (json!([0.1, 0.2, 0.3]), "0.09999999999999999"),
            (json!([1e-300, 3e-300]), "1.4142135623730952e-300"),
            (json!([0.5, 0.5]), "0.0"),
            (
                json!([-0.25, 0.125, 0.0, 0.3333333333333333]),
                "0.24384791480665885",
            ),
            (json!([1, 2.5, true]), "0.8660254037844386"),
        ];
        for (values, want) in cases {
            let got = stdev(values.as_array().unwrap()).unwrap();
            assert_eq!(crate::py::repr(&got), *want, "{values}");
        }
        assert_eq!(
            stdev(&[json!(1)]).unwrap_err().exception.as_deref(),
            Some("StatisticsError")
        );
        assert_eq!(
            pstdev(&[json!("a")]).unwrap_err().exception.as_deref(),
            Some("TypeError")
        );
    }
}
