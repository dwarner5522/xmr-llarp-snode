"""Partially blind RSA signatures (milestone G2): RSAPBSSA-SHA384-PSS-Randomized from
draft-irtf-cfrg-partially-blind-rsa-02, which builds on RSA blind signatures (RFC 9474).

Why partially blind: an access lease must carry its expiry where the signer can see it,
or a miner could have leases signed now for any future time and use them later without
hashing. The scheme derives a separate public exponent from public metadata (`info`, here
the chain and the lease's expiry), so one published key signs every period, while the
message (the lease's random ID) stays hidden from the signer. The signer can't link a
lease to the session it signed for: every lease is equally consistent with every blinded
request it saw in that period.

Pure Python (the modular arithmetic is Python's own big integers); keys need safe primes,
made with `openssl prime -generate -safe`. Checked against the draft's test vectors
(tests/data/pbrsa_vectors.json).
"""

import hashlib
import hmac
import math
import secrets
import subprocess

HASH = hashlib.sha384
HLEN = 48
SALT_LEN = 48  # the PSS variant (not PSSZERO)
PREFIX_LEN = 32  # PrepareRandomize
MODULUS_BITS = 2048


class BlindRsaError(Exception):
    pass


def i2osp(x, length):
    return x.to_bytes(length, "big")


def os2ip(b):
    return int.from_bytes(b, "big")


def _modulus_len(n):
    return (n.bit_length() + 7) // 8


def hkdf(ikm, salt, info, length):
    prk = hmac.new(salt, ikm, HASH).digest()
    out, block, i = b"", b"", 1
    while len(out) < length:
        block = hmac.new(prk, block + info + bytes([i]), HASH).digest()
        out += block
        i += 1
    return out[:length]


def derive_exponent(n, info):
    """DerivePublicKey: the exponent e' for this metadata."""
    k = _modulus_len(n)
    lam = k // 2
    expanded = bytearray(hkdf(b"key" + info + b"\x00", i2osp(n, k), b"PBRSA", lam + 16))
    expanded[0] &= 0x3F
    expanded[lam - 1] |= 0x01
    return os2ip(bytes(expanded[:lam]))


def _mgf1(seed, length):
    out = b""
    for c in range(math.ceil(length / HLEN)):
        out += HASH(seed + c.to_bytes(4, "big")).digest()
    return out[:length]


def pss_encode(message, em_bits, salt):
    """EMSA-PSS-ENCODE (RFC 8017 9.1.1), SHA-384, MGF1-SHA-384."""
    em_len = (em_bits + 7) // 8
    m_hash = HASH(message).digest()
    if em_len < HLEN + len(salt) + 2:
        raise BlindRsaError("encoding error")
    h = HASH(b"\x00" * 8 + m_hash + salt).digest()
    db = b"\x00" * (em_len - len(salt) - HLEN - 2) + b"\x01" + salt
    masked = bytearray(a ^ b for a, b in zip(db, _mgf1(h, em_len - HLEN - 1)))
    masked[0] &= 0xFF >> (8 * em_len - em_bits)
    return bytes(masked) + h + b"\xbc"


def pss_verify(message, em, em_bits):
    """EMSA-PSS-VERIFY (RFC 8017 9.1.2) with a 48-byte salt."""
    em_len = (em_bits + 7) // 8
    if len(em) != em_len or em_len < HLEN + SALT_LEN + 2 or em[-1] != 0xBC:
        return False
    masked, h = em[:em_len - HLEN - 1], em[em_len - HLEN - 1:-1]
    top = 0xFF >> (8 * em_len - em_bits)
    if masked[0] & ~top & 0xFF:
        return False
    db = bytearray(a ^ b for a, b in zip(masked, _mgf1(h, em_len - HLEN - 1)))
    db[0] &= top
    pad = em_len - HLEN - SALT_LEN - 2
    if any(db[:pad]) or db[pad] != 0x01:
        return False
    salt = bytes(db[-SALT_LEN:]) if SALT_LEN else b""
    return hmac.compare_digest(h, HASH(b"\x00" * 8 + HASH(message).digest() + salt).digest())


def msg_prime(info, msg):
    return b"msg" + len(info).to_bytes(4, "big") + info + msg


def prepare(msg):
    """PrepareRandomize: a random 32-byte prefix, so equal messages give unequal
    signatures. The signed input (prefix + msg) is what's carried and verified."""
    return secrets.token_bytes(PREFIX_LEN) + msg


# ---------------------------------------------------------------- client side


def blind(n, input_msg, info, r=None, salt=None):
    """(blind_msg, inv). r and salt are for test vectors only."""
    k = _modulus_len(n)
    salt = secrets.token_bytes(SALT_LEN) if salt is None else salt
    m = os2ip(pss_encode(msg_prime(info, input_msg), n.bit_length() - 1, salt))
    if math.gcd(m, n) != 1:
        raise BlindRsaError("invalid input")
    while r is None:
        r = secrets.randbelow(n - 1) + 1
        if math.gcd(r, n) != 1:
            r = None
    inv = pow(r, -1, n)
    z = m * pow(r, derive_exponent(n, info), n) % n
    return i2osp(z, k), inv


def finalize(n, input_msg, info, blind_sig, inv):
    k = _modulus_len(n)
    if len(blind_sig) != k:
        raise BlindRsaError("unexpected input size")
    sig = i2osp(os2ip(blind_sig) * inv % n, k)
    if not verify(n, input_msg, info, sig):
        raise BlindRsaError("invalid signature")
    return sig


def verify(n, input_msg, info, sig):
    """RSASSA-PSS-VERIFY under the exponent derived from info."""
    k = _modulus_len(n)
    if len(sig) != k:
        return False
    s = os2ip(sig)
    if s >= n:
        return False
    em_bits = n.bit_length() - 1
    em = i2osp(pow(s, derive_exponent(n, info), n), (em_bits + 7) // 8)
    return pss_verify(msg_prime(info, input_msg), em, em_bits)


# ---------------------------------------------------------------- signer side


class SigningKey:
    """A modulus of two safe primes; signs blinded messages under per-info exponents."""

    def __init__(self, p, q):
        if p == q:
            raise BlindRsaError("p and q must differ")
        self.p, self.q = p, q
        self.n = p * q
        self.phi = (p - 1) * (q - 1)
        if self.n.bit_length() not in (2048, 3072, 4096) or _modulus_len(self.n) & (_modulus_len(self.n) - 1):
            raise BlindRsaError("the modulus must be 2048 or 4096 bits")
        self._derived = {}

    def _keys(self, info):
        if info not in self._derived:
            e = derive_exponent(self.n, info)
            if len(self._derived) >= 8:  # only a few periods are ever in use
                self._derived.pop(next(iter(self._derived)))
            self._derived[info] = (e, pow(e, -1, self.phi))
        return self._derived[info]

    def blind_sign(self, blind_msg, info):
        k = _modulus_len(self.n)
        if len(blind_msg) != k:
            raise BlindRsaError("unexpected input size")
        m = os2ip(blind_msg)
        if m >= self.n:
            raise BlindRsaError("message out of range")
        e, d = self._keys(info)
        # CRT signing, then the check the draft requires
        dp, dq = d % (self.p - 1), d % (self.q - 1)
        sp, sq = pow(m, dp, self.p), pow(m, dq, self.q)
        s = sq + self.q * ((sp - sq) * pow(self.q, -1, self.p) % self.p)
        if pow(s, e, self.n) != m:
            raise BlindRsaError("signing failure")
        return i2osp(s, k)

    def to_json(self):
        return {"scheme": "RSAPBSSA-SHA384-PSS-Randomized", "p": format(self.p, "x"), "q": format(self.q, "x")}

    @classmethod
    def from_json(cls, d):
        return cls(int(d["p"], 16), int(d["q"], 16))

    @classmethod
    def generate(cls, bits=MODULUS_BITS, openssl="openssl"):
        """Two safe primes from openssl (about a second each for 2048-bit keys)."""
        while True:
            p, q = (_safe_prime(bits // 2, openssl) for _ in range(2))
            if p != q and (p * q).bit_length() == bits:
                return cls(p, q)


def _safe_prime(bits, openssl):
    try:
        out = subprocess.run([openssl, "prime", "-generate", "-safe", "-bits", str(bits)],
                             capture_output=True, text=True, timeout=600, check=True)
    except (OSError, subprocess.SubprocessError) as e:
        raise BlindRsaError(f"can't generate a safe prime with openssl: {e}") from None
    p = int(out.stdout.strip())
    if p.bit_length() != bits:
        raise BlindRsaError("openssl returned a prime of the wrong size")
    return p


def public_hex(n):
    return format(n, "x").rjust(_modulus_len(n) * 2, "0")

