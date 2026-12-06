"""
sm3.py — 纯 Python 实现的 SM3 国密哈希算法（标准库实现，无外部依赖）

仅用于抖音 a_bogus 签名生成。
标准参考：GB/T 32905-2016
"""

import struct

# SM3 初始向量（8 个 32 位字）
_IV = [
    0x7380166F, 0x4914B2B9, 0x172442D7, 0xDA8A0600,
    0xA96F30BC, 0x163138AA, 0xE38DEE4D, 0xB0FB0E4E,
]

# 常量 T[j]：前 16 轮 0x79CC4519，后 48 轮 0x7A879D8A
_T = [0x79CC4519] * 16 + [0x7A879D8A] * 48

_MASK = 0xFFFFFFFF


def _rotl(x: int, n: int) -> int:
    """32 位循环左移"""
    x &= _MASK
    return ((x << n) | (x >> (32 - n))) & _MASK


def _ff(x: int, y: int, z: int, j: int) -> int:
    """布尔函数 FF"""
    if j < 16:
        return x ^ y ^ z
    return (x & y) | (x & z) | (y & z)


def _gg(x: int, y: int, z: int, j: int) -> int:
    """布尔函数 GG"""
    if j < 16:
        return x ^ y ^ z
    return (x & y) | ((~x) & z)


def _p0(x: int) -> int:
    """置换函数 P0"""
    return x ^ _rotl(x, 9) ^ _rotl(x, 17)


def _p1(x: int) -> int:
    """置换函数 P1"""
    return x ^ _rotl(x, 15) ^ _rotl(x, 23)


def _compress(v: list, block: bytes) -> list:
    """压缩函数：处理单个 512 位（64 字节）分组"""
    w = list(struct.unpack(">16I", block))
    # 消息扩展：W[16..67]
    for j in range(16, 68):
        x = _p1(w[j - 16] ^ w[j - 9] ^ _rotl(w[j - 3], 15)) ^ _rotl(w[j - 13], 7) ^ w[j - 6]
        w.append(x & _MASK)
    # W'[0..63] = W[j] ^ W[j+4]
    w1 = [w[j] ^ w[j + 4] for j in range(64)]

    a, b, c, d, e, f, g, h = v
    for j in range(64):
        ss1 = _rotl((_rotl(a, 12) + e + _rotl(_T[j], j % 32)) & _MASK, 7)
        ss2 = ss1 ^ _rotl(a, 12)
        tt1 = (_ff(a, b, c, j) + d + ss2 + w1[j]) & _MASK
        tt2 = (_gg(e, f, g, j) + h + ss1 + w[j]) & _MASK
        d = c
        c = _rotl(b, 9)
        b = a
        a = tt1
        h = g
        g = _rotl(f, 19)
        f = e
        e = _p0(tt2)
    return [x ^ y for x, y in zip(v, [a, b, c, d, e, f, g, h])]


def sm3(data: bytes) -> bytes:
    """SM3 哈希，输入 bytes，输出 32 字节摘要"""
    if isinstance(data, str):
        data = data.encode("utf-8")
    v = list(_IV)
    # 填充：先补一个 1 位(0x80)，再补 0 使长度 ≡ 56 (mod 64)，最后 8 字节大端比特长度
    ml = len(data) * 8
    data = data + b"\x80"
    data += b"\x00" * ((56 - len(data)) % 64)
    data += struct.pack(">Q", ml)
    for i in range(0, len(data), 64):
        v = _compress(v, data[i:i + 64])
    return struct.pack(">8I", *v)


def sm3_hex(data) -> str:
    """SM3 哈希，返回 64 位十六进制字符串"""
    return sm3(data).hex()


if __name__ == "__main__":
    # 标准测试向量（已与 OpenSSL 3.x 交叉验证）
    assert sm3_hex(b"") == "1ab21d8355cfa17f8e61194831e81a8f22bec8c728fefb747ed035eb5082aa2b", "SM3('') 失败"
    assert sm3_hex(b"abc") == "66c7f0f462eeedd9d1f2d46bdc10e4e24167c4875cf2f7a2297da02b8f4ba8e0", "SM3('abc') 失败"
    print("SM3('')       =", sm3_hex(b""))
    print("SM3('abc')    =", sm3_hex(b"abc"))
    print("SM3('a'*1000) =", sm3_hex(b"a" * 1000))
    print("SM3 测试向量全部通过（与 OpenSSL 一致）")


def sm3_to_array(data) -> list:
    """SM3 摘要转为 32 个整数的列表（供 a_bogus 签名使用）
    str 按 UTF-8 哈希；bytes 原样哈希；int 列表按原始字节哈希。"""
    if isinstance(data, str):
        raw = data.encode("utf-8")
    elif isinstance(data, bytes):
        raw = data
    else:
        raw = bytes(data)
    return list(sm3(raw))
