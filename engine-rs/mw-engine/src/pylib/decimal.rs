//! Python's `decimal.Decimal` in the default context (28 significant digits, ROUND_HALF_EVEN), for
//! the operations the engine uses: construction from `str(int)` or `repr(float)`, `+`, `-`, `*`,
//! `/` by a small integer, `quantize(..., rounding=ROUND_DOWN)`, comparison with zero and
//! `float(d)`. The algorithms follow `_pydecimal` step by step (CPython's `_decimal` gives the same
//! results, as both implement the General Decimal Arithmetic specification). Coefficients are
//! decimal digit strings of any length. Exponents far beyond the engine's range (near the context's
//! Emax or Etiny) are not modelled.

use mw_store::{Error, FALLBACK};
use std::cmp::Ordering;

pub const PREC: usize = 28;
const EMAX: i64 = 999_999;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Decimal {
    pub neg: bool,
    /// Most significant digit first, no leading zeros; `[0]` for zero.
    pub digits: Vec<u8>,
    pub exp: i64,
}

fn strip(mut d: Vec<u8>) -> Vec<u8> {
    let zeros = d.iter().take_while(|&&x| x == 0).count();
    if zeros == d.len() {
        return vec![0];
    }
    d.drain(..zeros);
    d
}

fn cmp_digits(a: &[u8], b: &[u8]) -> Ordering {
    a.len().cmp(&b.len()).then_with(|| a.cmp(b))
}

fn add_digits(a: &[u8], b: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(a.len().max(b.len()) + 1);
    let (mut i, mut j, mut carry) = (a.len(), b.len(), 0u8);
    while i > 0 || j > 0 || carry > 0 {
        let x = if i > 0 { a[i - 1] } else { 0 };
        let y = if j > 0 { b[j - 1] } else { 0 };
        let s = x + y + carry;
        out.push(s % 10);
        carry = s / 10;
        i = i.saturating_sub(1);
        j = j.saturating_sub(1);
    }
    out.reverse();
    strip(out)
}

/// `a - b` for `a >= b`.
fn sub_digits(a: &[u8], b: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(a.len());
    let (mut i, mut j, mut borrow) = (a.len(), b.len(), 0i8);
    while i > 0 {
        let x = a[i - 1] as i8;
        let y = if j > 0 { b[j - 1] as i8 } else { 0 };
        let mut s = x - y - borrow;
        borrow = 0;
        if s < 0 {
            s += 10;
            borrow = 1;
        }
        out.push(s as u8);
        i -= 1;
        j = j.saturating_sub(1);
    }
    out.reverse();
    strip(out)
}

fn mul_digits(a: &[u8], b: &[u8]) -> Vec<u8> {
    let mut acc = vec![0u32; a.len() + b.len()];
    for (i, &x) in a.iter().rev().enumerate() {
        for (j, &y) in b.iter().rev().enumerate() {
            acc[i + j] += u32::from(x) * u32::from(y);
        }
        // Keep every cell small enough to never overflow.
        let mut carry = 0;
        for cell in acc.iter_mut() {
            let v = *cell + carry;
            *cell = v % 10;
            carry = v / 10;
        }
    }
    let out: Vec<u8> = acc.iter().rev().map(|&d| d as u8).collect();
    strip(out)
}

/// `divmod(a, d)` for a divisor below 10**18.
fn divmod_small(a: &[u8], d: u64) -> (Vec<u8>, u64) {
    let mut q = Vec::with_capacity(a.len());
    let mut r: u64 = 0;
    for &x in a {
        let cur = r * 10 + u64::from(x);
        q.push((cur / d) as u8);
        r = cur % d;
    }
    (strip(q), r)
}

fn small(d: &[u8]) -> Option<u64> {
    if d.len() > 18 {
        return None;
    }
    Some(d.iter().fold(0u64, |acc, &x| acc * 10 + u64::from(x)))
}

fn increment(d: &[u8]) -> Vec<u8> {
    add_digits(d, &[1])
}

fn all_zeros(d: &[u8], from: usize) -> bool {
    d.iter().skip(from).all(|&x| x == 0)
}

/// `_round_half_up(self, prec)`.
fn round_half_up(d: &[u8], prec: usize) -> i32 {
    if d.get(prec).is_some_and(|&x| x >= 5) {
        1
    } else if all_zeros(d, prec) {
        0
    } else {
        -1
    }
}

/// `_round_half_even(self, prec)`.
fn round_half_even(d: &[u8], prec: usize) -> i32 {
    let exact_half = d.get(prec) == Some(&5) && all_zeros(d, prec + 1);
    if exact_half && (prec == 0 || d[prec - 1].is_multiple_of(2)) {
        -1
    } else {
        round_half_up(d, prec)
    }
}

/// `_round_down(self, prec)`.
fn round_down(d: &[u8], prec: usize) -> i32 {
    if all_zeros(d, prec) { 0 } else { -1 }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Rounding {
    HalfEven,
    Down,
}

fn invalid() -> Error {
    Error::raised("InvalidOperation")
}

impl Decimal {
    pub fn zero() -> Self {
        Decimal {
            neg: false,
            digits: vec![0],
            exp: 0,
        }
    }

    /// `Decimal(text)` for the forms `str(int)` and `repr(float)` produce.
    pub fn parse(text: &str) -> Result<Self, Error> {
        let fallback = || Error::new(FALLBACK, "decimal literal outside the supported forms");
        let (neg, rest) = match text.strip_prefix('-') {
            Some(r) => (true, r),
            None => (false, text),
        };
        let (mantissa, exponent) = match rest.find(['e', 'E']) {
            Some(i) => (
                &rest[..i],
                rest[i + 1..].parse::<i64>().map_err(|_| fallback())?,
            ),
            None => (rest, 0),
        };
        let (whole, frac) = match mantissa.find('.') {
            Some(i) => (&mantissa[..i], &mantissa[i + 1..]),
            None => (mantissa, ""),
        };
        if whole.is_empty() && frac.is_empty() {
            return Err(fallback());
        }
        let mut digits = Vec::new();
        for ch in whole.chars().chain(frac.chars()) {
            let d = ch.to_digit(10).ok_or_else(fallback)?;
            digits.push(d as u8);
        }
        Ok(Decimal {
            neg,
            digits: strip(digits),
            exp: exponent - frac.len() as i64,
        })
    }

    pub fn from_int(i: i64) -> Self {
        let mut d = Decimal::parse(&i.unsigned_abs().to_string()).unwrap_or_else(|_| Self::zero());
        d.neg = i < 0;
        d
    }

    pub fn is_zero(&self) -> bool {
        self.digits == [0]
    }

    fn adjusted(&self) -> i64 {
        self.exp + self.digits.len() as i64 - 1
    }

    /// `float(self)`: correctly rounded, as Python converts through the decimal string.
    pub fn to_f64(&self) -> f64 {
        let text: String = self.digits.iter().map(|d| (b'0' + d) as char).collect();
        let sign = if self.neg { "-" } else { "" };
        format!("{sign}{text}e{}", self.exp)
            .parse::<f64>()
            .unwrap_or(f64::NAN)
    }

    /// `str(self)` (scientific form when Python uses it).
    pub fn to_str(&self) -> String {
        let text: String = self.digits.iter().map(|d| (b'0' + d) as char).collect();
        let sign = if self.neg { "-" } else { "" };
        let leftdigits = self.exp + text.len() as i64;
        let dotplace = if self.exp <= 0 && leftdigits > -6 {
            leftdigits
        } else {
            1
        };
        let (int_part, frac_part) = if dotplace <= 0 {
            (
                "0".to_string(),
                format!(".{}{}", "0".repeat((-dotplace) as usize), text),
            )
        } else if dotplace >= text.len() as i64 {
            (
                format!(
                    "{text}{}",
                    "0".repeat((dotplace - text.len() as i64) as usize)
                ),
                String::new(),
            )
        } else {
            let (a, b) = text.split_at(dotplace as usize);
            (a.to_string(), format!(".{b}"))
        };
        let exp = if leftdigits == dotplace {
            String::new()
        } else {
            let e = leftdigits - dotplace;
            format!("E{}{e}", if e >= 0 { "+" } else { "" })
        };
        format!("{sign}{int_part}{frac_part}{exp}")
    }

    /// `_rescale(exp, rounding)`.
    fn rescale(&self, exp: i64, rounding: Rounding) -> Decimal {
        if self.is_zero() {
            return Decimal {
                neg: self.neg,
                digits: vec![0],
                exp,
            };
        }
        if self.exp >= exp {
            let mut digits = self.digits.clone();
            digits.extend(std::iter::repeat_n(0, (self.exp - exp) as usize));
            return Decimal {
                neg: self.neg,
                digits,
                exp,
            };
        }
        let mut source = self.digits.clone();
        let mut keep = self.digits.len() as i64 + self.exp - exp;
        if keep < 0 {
            source = vec![1];
            keep = 0;
        }
        let keep = keep as usize;
        let changed = match rounding {
            Rounding::HalfEven => round_half_even(&source, keep),
            Rounding::Down => round_down(&source, keep),
        };
        let mut coeff = strip(source[..keep].to_vec());
        if changed == 1 {
            coeff = increment(&coeff);
        }
        Decimal {
            neg: self.neg,
            digits: coeff,
            exp,
        }
    }

    /// `_fix(context)`: round to the context's precision.
    fn fix(self) -> Result<Decimal, Error> {
        if self.is_zero() {
            return Ok(self);
        }
        let len = self.digits.len() as i64;
        let mut exp_min = len + self.exp - PREC as i64;
        if self.exp < exp_min {
            let keep = (len + self.exp - exp_min) as usize;
            let changed = round_half_even(&self.digits, keep);
            let mut coeff = strip(self.digits[..keep].to_vec());
            if changed > 0 {
                coeff = increment(&coeff);
                if coeff.len() > PREC {
                    coeff.pop();
                    exp_min += 1;
                }
            }
            let ans = Decimal {
                neg: self.neg,
                digits: coeff,
                exp: exp_min,
            };
            if ans.adjusted() > EMAX {
                return Err(Error::new(FALLBACK, "decimal overflow"));
            }
            return Ok(ans);
        }
        if self.adjusted() > EMAX {
            return Err(Error::new(FALLBACK, "decimal overflow"));
        }
        Ok(self)
    }

    /// `self * other`.
    pub fn mul(&self, other: &Decimal) -> Result<Decimal, Error> {
        let neg = self.neg ^ other.neg;
        let exp = self.exp + other.exp;
        if self.is_zero() || other.is_zero() {
            return Decimal {
                neg,
                digits: vec![0],
                exp,
            }
            .fix();
        }
        Decimal {
            neg,
            digits: mul_digits(&self.digits, &other.digits),
            exp,
        }
        .fix()
    }

    /// `self / other` for a nonzero divisor whose coefficient is below 10**18.
    pub fn div(&self, other: &Decimal) -> Result<Decimal, Error> {
        if other.is_zero() {
            return Err(Error::raised("DivisionByZero"));
        }
        let neg = self.neg ^ other.neg;
        if self.is_zero() {
            return Decimal {
                neg,
                digits: vec![0],
                exp: self.exp - other.exp,
            }
            .fix();
        }
        let shift = other.digits.len() as i64 - self.digits.len() as i64 + PREC as i64 + 1;
        let mut exp = self.exp - other.exp - shift;
        let divisor = small(&other.digits)
            .filter(|_| shift >= 0)
            .ok_or_else(|| Error::new(FALLBACK, "decimal divisor outside the supported range"))?;
        let mut dividend = self.digits.clone();
        dividend.extend(std::iter::repeat_n(0, shift as usize));
        let (mut coeff, remainder) = divmod_small(&dividend, divisor);
        if remainder != 0 {
            // Not exact: make the last digit sticky so rounding sees the remainder.
            if coeff.last().is_some_and(|&d| d % 5 == 0) {
                coeff = increment(&coeff);
            }
        } else {
            // Exact: get as close to the ideal exponent as possible.
            let ideal = self.exp - other.exp;
            while exp < ideal && coeff.len() > 1 && coeff.last() == Some(&0) {
                coeff.pop();
                exp += 1;
            }
        }
        Decimal {
            neg,
            digits: coeff,
            exp,
        }
        .fix()
    }

    pub fn negate(&self) -> Decimal {
        Decimal {
            neg: !self.neg,
            ..self.clone()
        }
    }

    /// `self + other`.
    pub fn add(&self, other: &Decimal) -> Result<Decimal, Error> {
        let exp = self.exp.min(other.exp);
        if self.is_zero() && other.is_zero() {
            return Decimal {
                neg: self.neg && other.neg,
                digits: vec![0],
                exp,
            }
            .fix();
        }
        if self.is_zero() {
            let exp = exp.max(other.exp - PREC as i64 - 1);
            return other.rescale(exp, Rounding::HalfEven).fix();
        }
        if other.is_zero() {
            let exp = exp.max(self.exp - PREC as i64 - 1);
            return self.rescale(exp, Rounding::HalfEven).fix();
        }
        // `_normalize(op1, op2, prec)`.
        let (mut op1, mut op2) = (self.clone(), other.clone());
        {
            let (tmp, small_op) = if op1.exp < op2.exp {
                (&mut op2, &mut op1)
            } else {
                (&mut op1, &mut op2)
            };
            let tmp_len = tmp.digits.len() as i64;
            let other_len = small_op.digits.len() as i64;
            let e = tmp.exp + (-1i64).min(tmp_len - PREC as i64 - 2);
            if other_len + small_op.exp - 1 < e {
                small_op.digits = vec![1];
                small_op.exp = e;
            }
            tmp.digits
                .extend(std::iter::repeat_n(0, (tmp.exp - small_op.exp) as usize));
            tmp.exp = small_op.exp;
        }
        let (neg, digits) = if op1.neg != op2.neg {
            match cmp_digits(&op1.digits, &op2.digits) {
                Ordering::Equal => {
                    return Decimal {
                        neg: false,
                        digits: vec![0],
                        exp,
                    }
                    .fix();
                }
                Ordering::Less => std::mem::swap(&mut op1, &mut op2),
                Ordering::Greater => {}
            }
            (op1.neg, sub_digits(&op1.digits, &op2.digits))
        } else {
            (op1.neg, add_digits(&op1.digits, &op2.digits))
        };
        Decimal {
            neg,
            digits,
            exp: op1.exp,
        }
        .fix()
    }

    /// `self - other`.
    pub fn sub(&self, other: &Decimal) -> Result<Decimal, Error> {
        self.add(&other.negate())
    }

    /// `self.quantize(Decimal(f"1E{exp}"), rounding=rounding)`.
    pub fn quantize(&self, exp: i64, rounding: Rounding) -> Result<Decimal, Error> {
        if self.is_zero() {
            return Decimal {
                neg: self.neg,
                digits: vec![0],
                exp,
            }
            .fix();
        }
        let adjusted = self.adjusted();
        if adjusted > EMAX || adjusted - exp + 1 > PREC as i64 {
            return Err(invalid());
        }
        let ans = self.rescale(exp, rounding);
        if ans.adjusted() > EMAX || ans.digits.len() > PREC {
            return Err(invalid());
        }
        ans.fix()
    }
}

#[cfg(test)]
mod tests {
    //! Outcomes recorded from CPython 3.14's `decimal` module (default context).
    use super::*;

    fn d(s: &str) -> Decimal {
        Decimal::parse(s).unwrap()
    }

    #[test]
    fn arithmetic_matches_python() {
        // (a, b, str(a*b), str(a/b), str(a+b), str(a-b))
        let cases = [
            (
                "1234.5",
                "7",
                "8641.5",
                "176.3571428571428571428571429",
                "1241.5",
                "1227.5",
            ),
            (
                "100",
                "3",
                "300",
                "33.33333333333333333333333333",
                "103",
                "97",
            ),
            (
                "0.1",
                "1000000000000",
                "100000000000.0",
                "1E-13",
                "1000000000000.1",
                "-999999999999.9",
            ),
            (
                "1e-05",
                "7",
                "0.00007",
                "0.000001428571428571428571428571429",
                "7.00001",
                "-6.99999",
            ),
            (
                "999999999999.9999",
                "999999999999",
                "999999999998999900000000.0001",
                "1.000000000000999900000001000",
                "1999999999998.9999",
                "0.9999",
            ),
            ("-0.0", "5", "-0.0", "-0.0", "5.0", "-5.0"),
            (
                "12345678901234567",
                "999999999999",
                "1.234567890122222132109876543E+28",
                "12345.67890124691267890124691",
                "12346678901234566",
                "12344678901234568",
            ),
            (
                "5e-324",
                "3",
                "1.5E-323",
                "1.666666666666666666666666667E-324",
                "3.000000000000000000000000000",
                "-3.000000000000000000000000000",
            ),
            ("2.5", "2", "5.0", "1.25", "4.5", "0.5"),
            ("0", "9", "0", "0", "9", "-9"),
            (
                "0.30000000000000004",
                "999999999999",
                "299999999999.7000400000000000",
                "3.000000000003000400000003000E-13",
                "999999999999.3000000000000000",
                "-999999999998.7000000000000000",
            ),
            (
                "123456789012.34567",
                "1",
                "123456789012.34567",
                "123456789012.34567",
                "123456789013.34567",
                "123456789011.34567",
            ),
            (
                "1e+16",
                "3",
                "3E+16",
                "3333333333333333.333333333333",
                "10000000000000003",
                "9999999999999997",
            ),
        ];
        for (a, b, mul, div, add, sub) in cases {
            let (x, y) = (d(a), d(b));
            assert_eq!(x.mul(&y).unwrap().to_str(), mul, "{a} * {b}");
            assert_eq!(x.div(&y).unwrap().to_str(), div, "{a} / {b}");
            assert_eq!(x.add(&y).unwrap().to_str(), add, "{a} + {b}");
            assert_eq!(x.sub(&y).unwrap().to_str(), sub, "{a} - {b}");
        }
    }

    #[test]
    fn quantize_and_float_match_python() {
        // (value, str(value.quantize(Decimal("0.00000001"), rounding=ROUND_DOWN)), float(value))
        let cases = [
            (
                "176.3571428571428571428571429",
                "176.35714285",
                176.357_142_857_142_87,
            ),
            ("1E-13", "0E-8", 1e-13),
            ("-0.00", "-0E-8", -0.0),
            (
                "12345.67890124691368025926925",
                "12345.67890124",
                12_345.678_901_246_914,
            ),
            ("0.000000019", "1E-8", 1.9e-8),
            ("5E-324", "0E-8", 5e-324),
        ];
        for (v, q, f) in cases {
            assert_eq!(
                d(v).quantize(-8, Rounding::Down).unwrap().to_str(),
                q,
                "{v}"
            );
            assert_eq!(d(v).to_f64().to_bits(), f64::to_bits(f), "{v}");
        }
        assert_eq!(
            d("1E+21").quantize(-8, Rounding::Down).unwrap_err().message,
            "InvalidOperation"
        );
    }

    #[test]
    fn sums_match_python() {
        let mut a = d("0");
        let mut seen = Vec::new();
        for s in ["0.1", "0.2", "1e-30", "123456789012345678901234567.8"] {
            a = a.add(&d(s)).unwrap();
            seen.push(a.to_str());
        }
        assert_eq!(
            seen,
            [
                "0.1",
                "0.3",
                "0.3000000000000000000000000000",
                "123456789012345678901234568.1"
            ]
        );
        assert_eq!(
            d("1E+30").sub(&d("1e-30")).unwrap().to_str(),
            "1.000000000000000000000000000E+30"
        );
        assert_eq!(d("5e-324").sub(&d("0E-8")).unwrap().to_str(), "5E-324");
        assert_eq!(d("12.5").sub(&d("12.50")).unwrap().to_str(), "0.00");
    }
}
