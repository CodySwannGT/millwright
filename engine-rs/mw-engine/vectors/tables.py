"""Generate src/pylib/tables.rs: Python's own character classes. Run: python3 -I -B vectors/tables.py src/pylib/tables.rs"""
import re, sys, unicodedata
def ranges(pred):
    out=[]; start=None
    for i in range(0x110000):
        ok = (0xD800 > i or i > 0xDFFF) and pred(i)
        if ok and start is None: start=i
        if not ok and start is not None: out.append((start,i-1)); start=None
    if start is not None: out.append((start,0x10FFFF))
    return out
w=ranges(lambda i: re.match(r'\w',chr(i)) is not None)
d=ranges(lambda i: re.match(r'\d',chr(i)) is not None)
s=ranges(lambda i: re.match(r'\s',chr(i)) is not None)
sp=ranges(lambda i: chr(i).isspace())
assert s==sp
# digits: check each range consists of blocks of 10 where value=(cp-start)%10
for a,b in d:
    for c in range(a,b+1):
        assert unicodedata.decimal(chr(c))==(c-a)%10,(hex(a),hex(c))
# title vs upper differences per char
tit=[(i,chr(i).title(),chr(i).upper()) for i in range(0x110000) if not 0xD800<=i<=0xDFFF and chr(i).title()!=chr(i).upper()]
# Case maps, and the two properties Python's final-sigma rule reads (see text.rs), measured
# through str itself: lower(x + SIGMA) is final iff x is cased and not case-ignorable;
# lower("A" + x + SIGMA) is final iff x is case-ignorable or cased.
def mapped(f):
    return [(i, f(chr(i))) for i in range(0x110000) if not 0xD800<=i<=0xDFFF and f(chr(i)) != chr(i)]
low=mapped(str.lower); up=mapped(str.upper)
fin=lambda t: t.lower().endswith("\u03c2")
cased=ranges(lambda i: chr(i).islower() or chr(i).isupper() or chr(i).istitle())
ign=ranges(lambda i: fin("A"+chr(i)+"\u03a3") and not fin(chr(i)+"\u03a3"))
for i in range(0x110000):
    if 0xD800<=i<=0xDFFF: continue
    c=chr(i); a=fin(c+"\u03a3"); b=fin("A"+c+"\u03a3")
    is_c=c.islower() or c.isupper() or c.istitle()
    assert a == (is_c and not (b and not a)), hex(i)
alpha=ranges(lambda i: chr(i).isalpha())
upper_chars=ranges(lambda i: chr(i).isupper())
print(len(w),len(d),len(s),len(tit),len(low),len(up),len(cased),len(ign), unicodedata.unidata_version, file=sys.stderr)
def fmt(name, rs):
    body=",\n".join("    (0x%X, 0x%X)"%r for r in rs)
    return f"pub const {name}: &[(u32, u32)] = &[\n{body},\n];\n"
with open(sys.argv[1],'w') as f:
    f.write("//! Character classes of Python %s (Unicode %s), generated from `re` and `str` (see\n//! `vectors/tables.py`). Python's `\\w`, `\\d`, `\\s` and `str.isspace` differ from Rust's.\n\n" % (sys.version.split()[0], unicodedata.unidata_version))
    f.write("/// `\\w`: `str.isalnum()` or `_`.\n"+fmt("WORD", w))
    f.write("/// `\\d`: decimal digits; each range is whole blocks of ten starting at a zero.\n"+fmt("DIGIT", d))
    f.write("/// `\\s` and `str.isspace()`.\n"+fmt("SPACE", s))
    def pairs(name, doc, rows):
        f.write(f"/// {doc}\npub const {name}: &[(u32, &str)] = &[\n"+",\n".join("    (0x%X, %s)"%(i, '"'+''.join('\\u{%x}'%ord(ch) for ch in t)+'"') for i,t in rows)+",\n];\n")
    pairs("LOWER", "`str.lower()` of each character it changes (outside final sigma).", low)
    pairs("UPPER", "`str.upper()` of each character it changes.", up)
    f.write("/// Cased characters (Lowercase, Uppercase or Lt).\n"+fmt("CASED", cased))
    f.write("/// Case-ignorable characters, as Python's final-sigma rule skips them.\n"+fmt("CASE_IGNORABLE", ign))
    f.write("/// `str.isalpha()`: letters.\n"+fmt("ALPHA", alpha))
    f.write("/// `str.isupper()` of one character.\n"+fmt("UPPERCASE", upper_chars))
    f.write("/// Characters whose `str.title()` differs from `str.upper()`.\npub const TITLE: &[(u32, &str)] = &[\n"+",\n".join("    (0x%X, %s)"%(i, '"'+''.join('\\u{%x}'%ord(ch) for ch in t)+'"') for i,t,u in tit)+",\n];\n")
