"""Pure-Python RFC 8032 Ed25519 signing and verification using stdlib SHA-512.

Provides offline Ed25519 verification for signed calibration and proof receipts,
and deterministic signing of receipts an operator emits on a trusted host,
without adding native cryptographic dependencies to the kew wheel. Signing is
not constant-time: use it on the operator's own host, never inside a sandbox
shared with untrusted code.
"""

from __future__ import annotations

import hashlib

_P = (1 << 255) - 19
_L = (1 << 252) + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, _P - 2, _P)) % _P
_D2 = (2 * _D) % _P
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)
_BX = 15112221349535400772501151409588531511454012693041857206046113283949847762202
_BY = 46316835694926478169428394003475163141307993866256225615783033603165251855960

_Point = tuple[int, int, int, int]
_IDENTITY: _Point = (0, 1, 1, 0)
_BASE_POINT: _Point = (_BX, _BY, 1, (_BX * _BY) % _P)


def _point_add(p1: _Point, p2: _Point) -> _Point:
    x1, y1, z1, t1 = p1
    x2, y2, z2, t2 = p2
    a = ((y1 - x1) * (y2 - x2)) % _P
    b = ((y1 + x1) * (y2 + x2)) % _P
    c = (t1 * _D2 * t2) % _P
    d = (2 * z1 * z2) % _P
    e = b - a
    f = d - c
    g = d + c
    h = b + a
    return ((e * f) % _P, (g * h) % _P, (f * g) % _P, (e * h) % _P)


def _scalar_mult(scalar: int, point: _Point) -> _Point:
    result = _IDENTITY
    addend = point
    while scalar > 0:
        if scalar & 1:
            result = _point_add(result, addend)
        addend = _point_add(addend, addend)
        scalar >>= 1
    return result


def _recover_x(y: int, sign: int) -> int | None:
    x2 = ((y * y - 1) * pow(_D * y * y + 1, _P - 2, _P)) % _P
    if x2 == 0:
        return None if sign == 1 else 0
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P != 0:
        x = (x * _SQRT_M1) % _P
    if (x * x - x2) % _P != 0:
        return None
    return _P - x if (x & 1) != sign else x


def _decode_point(raw: bytes) -> _Point | None:
    encoded = int.from_bytes(raw, "little")
    sign = encoded >> 255
    y = encoded & ((1 << 255) - 1)
    if y >= _P:
        return None
    x = _recover_x(y, sign)
    if x is None:
        return None
    return (x, y, 1, (x * y) % _P)


def _point_equal(p1: _Point, p2: _Point) -> bool:
    x1, y1, z1, _ = p1
    x2, y2, z2, _ = p2
    return (x1 * z2 - x2 * z1) % _P == 0 and (y1 * z2 - y2 * z1) % _P == 0


def _encode_point(point: _Point) -> bytes:
    x, y, z, _ = point
    z_inv = pow(z, _P - 2, _P)
    affine_x = (x * z_inv) % _P
    affine_y = (y * z_inv) % _P
    return (affine_y | ((affine_x & 1) << 255)).to_bytes(32, "little")


def _expand_seed(seed: bytes) -> tuple[int, bytes]:
    if len(seed) != 32:
        raise ValueError("Ed25519 seed must be exactly 32 bytes")
    digest = hashlib.sha512(seed).digest()
    scalar = int.from_bytes(digest[:32], "little")
    scalar &= (1 << 254) - 8
    scalar |= 1 << 254
    return scalar, digest[32:]


def ed25519_public_key(seed: bytes) -> bytes:
    """Return the 32-byte Ed25519 public key for a 32-byte private *seed*.

    Raises ``ValueError`` when *seed* is not exactly 32 bytes.
    """
    scalar, _ = _expand_seed(seed)
    return _encode_point(_scalar_mult(scalar, _BASE_POINT))


def sign_ed25519(seed: bytes, message: bytes) -> bytes:
    """Return the deterministic 64-byte RFC 8032 Ed25519 signature of *message*.

    Raises ``ValueError`` when *seed* is not exactly 32 bytes.
    """
    scalar, prefix = _expand_seed(seed)
    public_key = _encode_point(_scalar_mult(scalar, _BASE_POINT))
    nonce = int.from_bytes(hashlib.sha512(prefix + message).digest(), "little") % _L
    r_bytes = _encode_point(_scalar_mult(nonce, _BASE_POINT))
    challenge = (
        int.from_bytes(
            hashlib.sha512(r_bytes + public_key + message).digest(), "little"
        )
        % _L
    )
    s = (nonce + challenge * scalar) % _L
    return r_bytes + s.to_bytes(32, "little")


def verify_ed25519_python(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """Verify a raw 64-byte Ed25519 signature in pure Python using stdlib SHA-512."""
    if len(public_key) != 32 or len(signature) != 64:
        return False
    pub_point = _decode_point(public_key)
    sig_r = _decode_point(signature[:32])
    sig_s = int.from_bytes(signature[32:], "little")
    if pub_point is None or sig_r is None or sig_s >= _L:
        return False
    digest = hashlib.sha512(signature[:32] + public_key + message).digest()
    k = int.from_bytes(digest, "little") % _L
    lhs = _scalar_mult(sig_s, _BASE_POINT)
    rhs = _point_add(sig_r, _scalar_mult(k, pub_point))
    return _point_equal(lhs, rhs)


def verify_ed25519(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """Verify a raw 64-byte Ed25519 *signature* over *message* for *public_key*.

    Uses the constant-time Rust ``kew-boundary`` binary when installed on
    ``PATH``, falling back transparently to :func:`verify_ed25519_python`.
    """
    from kew._boundary import verify_ed25519_via_boundary

    rust_result = verify_ed25519_via_boundary(public_key, message, signature)
    if rust_result is not None:
        return rust_result
    return verify_ed25519_python(public_key, message, signature)


__all__ = [
    "ed25519_public_key",
    "sign_ed25519",
    "verify_ed25519",
    "verify_ed25519_python",
]
