import json, random, struct, sys
r = random.Random(int(sys.argv[1]))
def f():
    k = r.random()
    if k < 0.3: return struct.unpack("d", r.randbytes(8))[0]
    if k < 0.6: return r.uniform(-1e6, 1e6)
    if k < 0.8: return float(r.choice([1, 10, 100, 1e15, 1e16, 1e-4, 1e-5, 0.5, 123456789.0]) * r.choice([1, -1, 1.5, 3.25]))
    return r.random() * 10 ** r.randint(-30, 30)
def s():
    pool = "ab\"\\\n\t\x00\x1f\x7f é中😀\u2028\ud7ff\ue000"
    return "".join(r.choice(pool) for _ in range(r.randint(0, 12)))
def v(d=0):
    k = r.randint(0, 7 if d < 3 else 4)
    if k == 0: return None
    if k == 1: return r.choice([True, False])
    if k == 2: return r.randint(-2**63, 2**64 - 1)
    if k == 3:
        x = f()
        return x if x == x and abs(x) != float("inf") else 0.25
    if k == 4: return s()
    if k in (5, 6): return [v(d + 1) for _ in range(r.randint(0, 4))]
    return {s(): v(d + 1) for _ in range(r.randint(0, 4))}
count = int(sys.argv[2])
print(json.dumps(["expect", count, 0, 0]))
for _ in range(count):
    print(json.dumps(["c", json.dumps(v(), sort_keys=True, separators=(",", ":"), allow_nan=False)]))
