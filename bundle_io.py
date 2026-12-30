#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Unity `.bundle` 底层读取与解码共享模块
====================================
提供：
1. GUPS AddressableShield (`0x29EFACA4`) 自包含头部校验与零拷贝流式视图 (`ShieldBundleFile`)。
2. 惰性 UnityFS 读取器 (`open_bundle_lazy` / `close_bundle_env`)，避免打开数百 MB
   大图集/音频包时一次性解压整个 `.resS` 导致内存暴涨。
3. `WZJS` v5/v6 二进制节点树解码器 (`wzjs_to_obj` / `decode_wzjs_from_raw`)。
4. Unity Classic SpriteSheet `.asset` / `.wzspritesheet` 解析器 (`parse_unity_spritesheet_asset`)。
"""

from __future__ import annotations

import bisect
import hashlib
import os
import struct
import sys
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

# ------------------------------ 常量定义 ------------------------------

SHIELD_MAGIC = b"\xa4\xac\xef\x29"
_SHIELD_HEADER_PREFIX_SIZE = 12
_SHIELD_KEY_SIZE = 32
_SHIELD_IV_SIZE = 16
_SHIELD_SHA256_SIZE = 32
_SHIELD_META_TRAILER_SIZE = _SHIELD_KEY_SIZE + _SHIELD_IV_SIZE + _SHIELD_SHA256_SIZE
_SHIELD_MAX_PLAIN_LEN = 4096
_SHIELD_MAX_CIPHER_LEN = 4112

_WZ_HEADER_SLOTS = {3: 4, 5: 8, 6: 10, 7: 12, 8: 14, 14: 16, 9: 18}
_WZ_OFF_BASE = 144


# ------------------------------ MonoBehaviour 头部与 WZJS 解码 ------------------------------


def mono_header_end(raw: bytes) -> int:
    """返回跳过 Unity MonoBehaviour 基础头后的载荷偏移，若不符合基础头则返回 0。"""
    if len(raw) < 32:
        return 0
    n = struct.unpack_from("<i", raw, 28)[0]
    if not (0 <= n <= 512):
        return 0
    end = 32 + ((n + 3) // 4) * 4
    return end if end <= len(raw) else 0


def _wz_i32(buf: bytes, off: int) -> int:
    return struct.unpack_from("<i", buf, off)[0]


def _wz_num(v: float) -> Any:
    if isinstance(v, float) and abs(v) < 1e12:
        bits = struct.pack("<f", v)
        exact = struct.unpack("<f", bits)[0]
        rounded = float(round(exact))
        if struct.pack("<f", rounded) == bits:
            return int(round(exact))
    return v


def _wz_pool(buf: bytes, start: int, count: int) -> List[str]:
    if count == 0:
        return []
    if count < 0 or start < 0 or start > len(buf):
        raise ValueError(f"Invalid WZJS string pool (start={start}, count={count})")
    need = (count + 1) * 4
    limit = len(buf) - need
    begin = start if start % 4 == 0 else (start + 3) & ~3
    if start < len(buf) and buf[start] != 0:
        begin = (start + 1 + 3) & ~3
    for table in range(begin, limit + 1, 4):
        if table + need > len(buf) or _wz_i32(buf, table) != 0:
            continue
        last = _wz_i32(buf, table + count * 4)
        if last < 0 or last > table - start:
            continue
        blob_end = start + last
        gap = table - blob_end
        if not (0 <= gap <= 7) or buf[blob_end:table] != b"\x00" * gap:
            continue
        offs = [_wz_i32(buf, table + 4 * i) for i in range(count + 1)]
        if any(offs[i] > offs[i + 1] for i in range(count)):
            continue
        blob = buf[start:blob_end]
        try:
            return [blob[offs[i] : offs[i + 1]].decode("utf-8") for i in range(count)]
        except UnicodeDecodeError:
            continue
    raise ValueError(f"Failed to align WZJS string pool (start={start}, count={count})")


def _wz_pool_fit(buf: bytes, start: int, header_count: int, need: int) -> List[str]:
    for count in (header_count, header_count + 1):
        if count < need:
            continue
        try:
            return _wz_pool(buf, start, count)
        except ValueError:
            continue
    return _wz_pool(buf, start, header_count)


def _wz_pool_indexed(
    buf: bytes, count: int, blob_rel: int, table_rel: int, need: int
) -> List[str]:
    """根据显式 `(count, blob_rel, table_rel)` 头部读取 WZJS v6 字符串池。"""
    if count <= 0 and need <= 0:
        return []
    blob_off = _WZ_OFF_BASE + blob_rel
    tbl_off = _WZ_OFF_BASE + table_rel
    if (
        count > 0
        and count >= need
        and 0 <= blob_off <= tbl_off
        and tbl_off + (count + 1) * 4 <= len(buf)
    ):
        offs = struct.unpack_from(f"<{count + 1}i", buf, tbl_off)
        if (
            offs[0] == 0
            and 0 <= offs[-1] <= tbl_off - blob_off
            and all(offs[i] <= offs[i + 1] for i in range(count))
        ):
            return [
                buf[blob_off + offs[i] : blob_off + offs[i + 1]].decode(
                    "utf-8", errors="replace"
                )
                for i in range(count)
            ]
    return _wz_pool_fit(buf, blob_off, count, need)


def is_wzjs_payload(payload: bytes) -> bool:
    """判断二进制载荷是否为 WZJS v5/v6。"""
    if len(payload) < 152:
        return False
    if payload[_WZ_OFF_BASE : _WZ_OFF_BASE + 4] != b"WZJS":
        return False
    ver = _wz_i32(payload, _WZ_OFF_BASE + 4)
    return ver in (5, 6)


def wzjs_to_obj(payload: bytes) -> Any:
    """将 WZJS v5/v6 二进制块解码为嵌套 Python dict / 基础类型。"""
    if len(payload) < 152 or payload[_WZ_OFF_BASE : _WZ_OFF_BASE + 4] != b"WZJS":
        raise ValueError("Payload is not WZJS")
    ver = _wz_i32(payload, _WZ_OFF_BASE + 4)
    if ver not in (5, 6):
        raise ValueError(f"Unsupported WZJS version: {ver}")

    hdr = struct.unpack_from("<36i", payload, 0)
    node_count = hdr[0]
    if node_count < 1 or 152 + node_count * 32 > len(payload):
        raise ValueError("Corrupt WZJS node table")

    nodes = [struct.unpack_from("<8i", payload, 152 + i * 32) for i in range(node_count)]
    max_name = max(n[1] for n in nodes)
    need_str = max((n[2] for n in nodes if n[0] in (11, 12, 15)), default=-1) + 1
    if ver >= 6:
        names = _wz_pool_indexed(payload, hdr[26], hdr[27], hdr[28], max_name + 1)
        strs = (
            _wz_pool_indexed(payload, hdr[32], hdr[33], hdr[34], need_str)
            if (hdr[32] or need_str > 0)
            else []
        )
    else:
        names = _wz_pool_fit(payload, _WZ_OFF_BASE + hdr[27], hdr[26], max_name + 1)
        strs = (
            _wz_pool_fit(payload, _WZ_OFF_BASE + hdr[33], hdr[32], need_str)
            if (hdr[32] or need_str > 0)
            else []
        )

    type3_map: Dict[int, List[int]] = {}
    n3 = 0
    o3 = 0
    if ver == 5:
        if hdr[4] > 0:
            p3 = _WZ_OFF_BASE + hdr[5]
            for _ in range(hdr[4]):
                nid, cnt = struct.unpack_from("<2i", payload, p3)
                p3 += 8
                type3_map[nid] = list(struct.unpack_from(f"<{cnt}i", payload, p3))
                p3 += cnt * 4
    else:
        n3, o3 = hdr[4], _WZ_OFF_BASE + hdr[5]

    def tbl(t: int) -> Tuple[int, int]:
        slot = _WZ_HEADER_SLOTS[t]
        return hdr[slot], _WZ_OFF_BASE + hdr[slot + 1]

    n5, o5 = tbl(5)
    n6, o6 = tbl(6)
    n7, o7 = tbl(7)
    n8, o8 = tbl(8)
    n14, o14 = tbl(14)
    n9, o9 = tbl(9)

    def val_of(idx: int) -> Any:
        tp, _, v_idx, first_ch, ch_cnt, _, _, _ = nodes[idx]
        if tp in (2, 18, 19):
            if ch_cnt <= 0:
                return {}
            out: Dict[str, Any] = {}
            for c in range(first_ch, first_ch + ch_cnt):
                k = names[nodes[c][1]]
                out[k] = val_of(c)
            return out
        if tp == 3:
            if ver == 5:
                return type3_map.get(idx, [])
            return (
                bool(payload[o3 + v_idx] != 0)
                if (0 <= v_idx < n3 and o3 + v_idx < len(payload))
                else False
            )
        if tp == 5:
            return struct.unpack_from("<h", payload, o5 + v_idx * 2)[0] if 0 <= v_idx < n5 else 0
        if tp == 6:
            return _wz_i32(payload, o6 + v_idx * 4) if 0 <= v_idx < n6 else 0
        if tp == 7:
            return struct.unpack_from("<q", payload, o7 + v_idx * 8)[0] if 0 <= v_idx < n7 else 0
        if tp == 8:
            return _wz_num(struct.unpack_from("<f", payload, o8 + v_idx * 4)[0]) if 0 <= v_idx < n8 else 0.0
        if tp == 9:
            return _wz_num(struct.unpack_from("<d", payload, o9 + v_idx * 8)[0]) if 0 <= v_idx < n9 else 0.0
        if tp == 11:
            return strs[v_idx] if 0 <= v_idx < len(strs) else ""
        if tp in (12, 15):
            return {"__uol__": strs[v_idx]} if 0 <= v_idx < len(strs) else None
        if tp == 14:
            if 0 <= v_idx < n14:
                vx, vy = struct.unpack_from("<2f", payload, o14 + v_idx * 8)
                return {"x": _wz_num(vx), "y": _wz_num(vy)}
            return {"x": 0, "y": 0}
        return None

    return val_of(0)


def decode_wzjs_from_raw(raw: bytes) -> Tuple[Optional[Any], Optional[int]]:
    """
    尝试从 MonoBehaviour 原始字节中跳过基础头并解码 WZJS。
    返回 (decoded_obj, wzjs_version)；若不是 WZJS 则返回 (None, None)。
    """
    end = mono_header_end(raw)
    candidates = [raw[end:]] if end else []
    candidates.append(raw)
    for payload in candidates:
        if is_wzjs_payload(payload):
            ver = _wz_i32(payload, _WZ_OFF_BASE + 4)
            return wzjs_to_obj(payload), ver
    return None, None


# ------------------------------ SpriteSheet 解析 ------------------------------


def parse_unity_spritesheet_asset(raw: bytes) -> Dict[str, Tuple[int, int, int, int, int]]:
    """解析 Unity Classic SpriteSheet MonoBehaviour，返回 {node_path: (page, x, y, w, h)}。"""
    end = mono_header_end(raw)
    pos = end if end > 0 else 36
    if pos + 4 > len(raw):
        return {}
    nlen = struct.unpack_from("<i", raw, pos)[0]
    if not (0 <= nlen <= 1024):
        return {}
    pos += 4 + ((nlen + 3) // 4) * 4
    if pos + 4 > len(raw):
        return {}
    page_cnt = struct.unpack_from("<i", raw, pos)[0]
    pos += 4
    if not (0 <= page_cnt <= 256):
        return {}
    for _ in range(page_cnt):
        if pos + 4 > len(raw):
            return {}
        glen = struct.unpack_from("<i", raw, pos)[0]
        if not (0 <= glen <= 256):
            return {}
        pos += 4 + ((glen + 3) // 4) * 4 + 8
    if pos + 4 > len(raw):
        return {}
    sprite_cnt = struct.unpack_from("<i", raw, pos)[0]
    pos += 4
    if not (0 <= sprite_cnt <= 200_000):
        return {}
    out: Dict[str, Tuple[int, int, int, int, int]] = {}
    sprite_keys: List[str] = []
    for _ in range(sprite_cnt):
        if pos + 4 > len(raw):
            break
        slen = struct.unpack_from("<i", raw, pos)[0]
        pos += 4
        if not (0 <= slen <= 1024) or pos + ((slen + 3) // 4) * 4 + 28 > len(raw):
            break
        spath = raw[pos : pos + slen].decode("utf-8", errors="replace")
        pos += ((slen + 3) // 4) * 4
        page_idx = struct.unpack_from("<i", raw, pos)[0]
        fx, fy, fw, fh, _, _ = struct.unpack_from("<6f", raw, pos + 4)
        pos += 28
        key = spath.replace("\\", "/").strip("/")
        sprite_keys.append(key)
        out[key] = (
            int(page_idx),
            int(round(fx)),
            int(round(fy)),
            max(0, int(round(fw))),
            max(0, int(round(fh))),
        )
    if pos + 4 <= len(raw):
        alias_cnt = struct.unpack_from("<i", raw, pos)[0]
        pos += 4
        if 0 < alias_cnt <= 200_000:
            for _ in range(alias_cnt):
                if pos + 4 > len(raw):
                    break
                alen = struct.unpack_from("<i", raw, pos)[0]
                pos += 4
                if not (0 <= alen <= 1024) or pos + ((alen + 3) // 4) * 4 + 4 > len(raw):
                    break
                apath = raw[pos : pos + alen].decode("utf-8", errors="replace")
                pos += ((alen + 3) // 4) * 4
                tidx = struct.unpack_from("<i", raw, pos)[0]
                pos += 4
                if 0 <= tidx < len(sprite_keys):
                    akey = apath.replace("\\", "/").strip("/")
                    if akey not in out:
                        out[akey] = out[sprite_keys[tidx]]
    if pos + 4 <= len(raw):
        pivot_alias_cnt = struct.unpack_from("<i", raw, pos)[0]
        pos += 4
        if 0 < pivot_alias_cnt <= 200_000:
            for _ in range(pivot_alias_cnt):
                if pos + 4 > len(raw):
                    break
                alen = struct.unpack_from("<i", raw, pos)[0]
                pos += 4
                if not (0 <= alen <= 1024) or pos + ((alen + 3) // 4) * 4 + 12 > len(raw):
                    break
                apath = raw[pos : pos + alen].decode("utf-8", errors="replace")
                pos += ((alen + 3) // 4) * 4
                tidx = struct.unpack_from("<i", raw, pos)[0]
                pos += 12
                if 0 <= tidx < len(sprite_keys):
                    akey = apath.replace("\\", "/").strip("/")
                    if akey not in out:
                        out[akey] = out[sprite_keys[tidx]]
    return out


# ------------------------------ AddressableShield (0x29EFACA4) ------------------------------


def is_shield_bundle(bundle_path: Path) -> bool:
    """检查文件是否以 GUPS AddressableShield 魔数 0x29EFACA4 开头。"""
    with bundle_path.open("rb") as fp:
        return fp.read(len(SHIELD_MAGIC)) == SHIELD_MAGIC


def _pkcs7_unpad(data: bytes) -> bytes:
    if not data or (len(data) % 16) != 0:
        raise ValueError(f"Invalid PKCS7 block length: {len(data)}")
    pad = data[-1]
    if pad < 1 or pad > 16 or data[-pad:] != bytes([pad]) * pad:
        raise ValueError("Invalid PKCS7 padding")
    return data[:-pad]


def _aes_cbc_decrypt(key: bytes, iv: bytes, ciphertext: bytes) -> bytes:
    """通过 pycryptodome 或 cryptography 解密 AES-256-CBC。"""
    try:
        from Crypto.Cipher import AES  # type: ignore

        return AES.new(key, AES.MODE_CBC, iv=iv).decrypt(ciphertext)
    except ImportError:
        try:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes  # type: ignore

            dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
            return dec.update(ciphertext) + dec.finalize()
        except ImportError as exc:
            raise RuntimeError(
                "读取 AddressableShield (0x29EFACA4) 封装的 .bundle 需要安装加密库，请先执行：\n"
                "    py -m pip install cryptography\n"
                "（或 py -m pip install pycryptodome）"
            ) from exc


def parse_shield_envelope(fp: Any) -> Tuple[bytes, int, int, bool]:
    """检测并解析 GUPS AddressableShield 自包含头部，返回 (plain_prefix, tail_offset, logical_size, is_shield)。"""
    fp.seek(0, os.SEEK_END)
    raw_size = int(fp.tell())
    fp.seek(0)
    head12 = fp.read(_SHIELD_HEADER_PREFIX_SIZE)
    if len(head12) < _SHIELD_HEADER_PREFIX_SIZE or head12[:4] != SHIELD_MAGIC:
        fp.seek(0)
        return b"", 0, raw_size, False

    _, plain_len, cipher_len = struct.unpack("<III", head12)
    if (
        not (0 <= plain_len <= _SHIELD_MAX_PLAIN_LEN)
        or not (16 <= cipher_len <= _SHIELD_MAX_CIPHER_LEN)
        or (cipher_len % 16) != 0
    ):
        raise ValueError(
            f"Invalid AddressableShield header lengths: plain={plain_len}, cipher={cipher_len}"
        )

    meta_len = cipher_len + _SHIELD_META_TRAILER_SIZE
    meta = fp.read(meta_len)
    if len(meta) < meta_len:
        raise ValueError(f"Truncated AddressableShield header ({len(meta)} < {meta_len})")

    ct = meta[:cipher_len]
    key = meta[cipher_len : cipher_len + _SHIELD_KEY_SIZE]
    iv = meta[cipher_len + _SHIELD_KEY_SIZE : cipher_len + _SHIELD_KEY_SIZE + _SHIELD_IV_SIZE]
    stored_sha = meta[cipher_len + _SHIELD_KEY_SIZE + _SHIELD_IV_SIZE : meta_len]
    calc_sha = hashlib.sha256(
        head12 + meta[: cipher_len + _SHIELD_KEY_SIZE + _SHIELD_IV_SIZE]
    ).digest()
    if stored_sha != calc_sha:
        raise ValueError("AddressableShield SHA-256 verification failed")

    pt = _pkcs7_unpad(_aes_cbc_decrypt(key, iv, ct))
    if len(pt) != plain_len:
        raise ValueError(
            f"AddressableShield plaintext length mismatch: {len(pt)} != {plain_len}"
        )
    tail_offset = _SHIELD_HEADER_PREFIX_SIZE + meta_len
    logical_size = len(pt) + max(0, raw_size - tail_offset)
    return pt, tail_offset, logical_size, True


class ShieldBundleFile:
    """支持随机定位的零拷贝文件视图，透明兼容普通 UnityFS 与 AddressableShield 封装。"""

    def __init__(
        self,
        bundle_path: Path,
        shield_info: Optional[Tuple[bytes, int, int, bool]] = None,
    ) -> None:
        self._fp = open(bundle_path, "rb")
        try:
            if shield_info is None:
                (
                    self._prefix,
                    self._tail_offset,
                    self._logical_size,
                    self._is_shield,
                ) = parse_shield_envelope(self._fp)
            else:
                (
                    self._prefix,
                    self._tail_offset,
                    self._logical_size,
                    self._is_shield,
                ) = shield_info
        except Exception:
            self._fp.close()
            raise
        self._pos = 0

    @property
    def closed(self) -> bool:
        return self._fp.closed

    @property
    def is_shield(self) -> bool:
        return self._is_shield

    @property
    def shield_info(self) -> Tuple[bytes, int, int, bool]:
        return (self._prefix, self._tail_offset, self._logical_size, self._is_shield)

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 0:
            nxt = offset
        elif whence == 1:
            nxt = self._pos + offset
        elif whence == 2:
            nxt = self._logical_size + offset
        else:
            raise ValueError(f"Invalid whence: {whence}")
        if nxt < 0:
            nxt = 0
        elif nxt > self._logical_size:
            nxt = self._logical_size
        self._pos = int(nxt)
        return self._pos

    def read(self, size: Optional[int] = -1) -> bytes:
        rem = self._logical_size - self._pos
        want = rem if (size is None or size < 0) else min(int(size), rem)
        if want <= 0:
            return b""
        plen = len(self._prefix)
        out = bytearray()
        if self._pos < plen:
            take = min(want, plen - self._pos)
            out.extend(self._prefix[self._pos : self._pos + take])
            self._pos += take
            want -= take
        if want > 0:
            self._fp.seek(self._tail_offset + (self._pos - plen))
            chunk = self._fp.read(want)
            out.extend(chunk)
            self._pos += len(chunk)
        return bytes(out)

    def close(self) -> None:
        self._fp.close()

    def __enter__(self) -> "ShieldBundleFile":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()


# ------------------------------ 惰性 UnityFS 读取器 ------------------------------


def _read_unityfs_range(
    fp: Any,
    u_offs: Sequence[int],
    c_offs: Sequence[int],
    u_sizes: Sequence[int],
    c_sizes: Sequence[int],
    flags: Sequence[int],
    abs_pos: int,
    size: int,
    block_cache: "OrderedDict[int, bytes]",
    max_block_cache: int,
) -> bytes:
    from UnityPy.helpers import CompressionHelper  # type: ignore

    if size <= 0 or not u_offs:
        return b""
    end_pos = abs_pos + size
    b_idx = bisect.bisect_right(u_offs, abs_pos) - 1
    if b_idx < 0:
        b_idx = 0
    out = bytearray()
    cur = abs_pos
    while cur < end_pos and b_idx < len(u_offs):
        blk = block_cache.get(b_idx)
        if blk is None:
            fp.seek(c_offs[b_idx])
            raw = fp.read(c_sizes[b_idx])
            ctype = int(flags[b_idx]) & 0x3F
            if ctype:
                blk = CompressionHelper.DECOMPRESSION_MAP[ctype](raw, u_sizes[b_idx])
            else:
                blk = raw
            block_cache[b_idx] = blk
            if len(block_cache) > max_block_cache:
                block_cache.popitem(last=False)
        else:
            block_cache.move_to_end(b_idx)
        blk_off = cur - u_offs[b_idx]
        if blk_off < 0:
            break
        take = min(end_pos - cur, len(blk) - blk_off)
        if take <= 0:
            break
        out.extend(memoryview(blk)[blk_off : blk_off + take])
        cur += take
        b_idx += 1
    return bytes(out)


class LazyUnityFSStream:
    """面向超大 UnityFS CAB / `.resS` 节点的线程安全按需解压流。"""

    def __init__(
        self,
        bundle_path: Path,
        u_offs: Sequence[int],
        c_offs: Sequence[int],
        u_sizes: Sequence[int],
        c_sizes: Sequence[int],
        flags: Sequence[int],
        sub_offset: int,
        sub_size: int,
        max_block_cache: int = 16,
        shield_info: Optional[Tuple[bytes, int, int, bool]] = None,
    ) -> None:
        self._bundle_path = bundle_path
        self._u_offs = list(u_offs)
        self._c_offs = list(c_offs)
        self._u_sizes = list(u_sizes)
        self._c_sizes = list(c_sizes)
        self._flags = list(flags)
        self._sub_offset = int(sub_offset)
        self._sub_size = int(sub_size)
        self._max_block_cache = max(2, int(max_block_cache))
        self._shield_info = shield_info
        self._pos = 0
        self._fp: Optional[Any] = None
        self._lock = threading.RLock()
        self._permanently_closed = False
        self._block_cache: "OrderedDict[int, bytes]" = OrderedDict()

    @property
    def closed(self) -> bool:
        return self._permanently_closed

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 0:
            nxt = offset
        elif whence == 1:
            nxt = self._pos + offset
        elif whence == 2:
            nxt = self._sub_size + offset
        else:
            raise ValueError(f"Invalid whence: {whence}")
        if nxt < 0:
            nxt = 0
        elif nxt > self._sub_size:
            nxt = self._sub_size
        self._pos = int(nxt)
        return self._pos

    def _ensure_fp(self) -> Any:
        if self._permanently_closed:
            raise ValueError("I/O operation on closed LazyUnityFSStream")
        if self._fp is None or self._fp.closed:
            if self._shield_info is not None and self._shield_info[3]:
                self._fp = ShieldBundleFile(self._bundle_path, shield_info=self._shield_info)
            else:
                self._fp = open(self._bundle_path, "rb")
        return self._fp

    def read(self, size: Optional[int] = -1) -> bytes:
        with self._lock:
            rem = self._sub_size - self._pos
            want = rem if (size is None or size < 0) else min(int(size), rem)
            if want <= 0:
                return b""
            fp = self._ensure_fp()
            data = _read_unityfs_range(
                fp,
                self._u_offs,
                self._c_offs,
                self._u_sizes,
                self._c_sizes,
                self._flags,
                self._sub_offset + self._pos,
                want,
                self._block_cache,
                self._max_block_cache,
            )
            self._pos += len(data)
            return data

    def close_permanent(self) -> None:
        with self._lock:
            self._permanently_closed = True
            self._block_cache.clear()
            if self._fp is not None:
                try:
                    self._fp.close()
                except Exception as exc:
                    print(f"[WARN] 关闭底层 bundle 句柄失败: {type(exc).__name__}: {exc}", file=sys.stderr)
                self._fp = None

    def close(self) -> None:
        self.close_permanent()


def close_bundle_env(env: Any) -> None:
    """释放惰性 UnityFS 读取器持有的所有底层文件流。"""
    if env is None:
        return
    streams = getattr(env, "_lazy_streams", None)
    if streams:
        for stream in streams:
            try:
                stream.close_permanent()
            except Exception as exc:
                print(f"[WARN] 关闭惰性流失败: {type(exc).__name__}: {exc}", file=sys.stderr)


def _fallback_unity_load(UnityPy: Any, bundle_path: Path, fp: ShieldBundleFile) -> Any:
    if fp.is_shield:
        fp.seek(0)
        env = UnityPy.load(fp.read())
    else:
        env = UnityPy.load(str(bundle_path))
    env._lazy_streams = []
    env._is_shield = fp.is_shield
    return env


def open_bundle_lazy(
    UnityPy: Any,
    bundle_path: Path,
    *,
    include_resources: bool = True,
) -> Any:
    """
    打开普通 UnityFS 或 AddressableShield (0x29EFACA4) `.bundle`。
    当 include_resources=False 时跳过 `.resS`/`.resource` 大流，适合高速探测或纯数据提取。
    """
    with ShieldBundleFile(bundle_path) as fp:
        shield_info = fp.shield_info
        # 仅在真实 UnityPy 内部模块完整时启用惰性块读取，否则回退标准 UnityPy.load
        try:
            from UnityPy import config as unity_config  # type: ignore
            from UnityPy.enums import ArchiveFlags, ArchiveFlagsOld  # type: ignore
            from UnityPy.environment import Environment  # type: ignore
            from UnityPy.files import BundleFile, SerializedFile  # type: ignore
            from UnityPy.files.File import File as UnityBaseFile  # type: ignore
            from UnityPy.helpers import CompressionHelper, ImportHelper  # type: ignore
            from UnityPy.helpers.UnityVersion import UnityVersion  # type: ignore
            from UnityPy.streams import EndianBinaryReader  # type: ignore
        except ImportError:
            return _fallback_unity_load(UnityPy, bundle_path, fp)

        cab_stream_threshold = 8 * 1024 * 1024 if not include_resources else 32 * 1024 * 1024
        reader = EndianBinaryReader(fp)
        signature = reader.read_string_to_null()
        if signature != "UnityFS":
            return _fallback_unity_load(UnityPy, bundle_path, fp)

        version = reader.read_u_int()
        version_player = reader.read_string_to_null()
        version_engine = reader.read_string_to_null()
        _total_size = reader.read_long()
        compressed_size = reader.read_u_int()
        uncompressed_size = reader.read_u_int()
        dataflags_val = reader.read_u_int()

        uv = None
        if version_engine and version_engine != "0.0.0":
            try:
                uv = UnityVersion.from_str(version_engine)
            except Exception:
                uv = None
        if uv is None or uv.major == 0:
            try:
                uv = UnityVersion.from_str(unity_config.get_fallback_version())
            except Exception:
                uv = UnityVersion.from_str("2022.3.0f1")
        vt = uv.as_tuple() if hasattr(uv, "as_tuple") else tuple(uv)

        if (
            vt < (2020,)
            or (vt[0] == 2020 and vt < (2020, 3, 34))
            or (vt[0] == 2021 and vt < (2021, 3, 2))
            or (vt[0] == 2022 and vt < (2022, 1, 1))
        ):
            dataflags: Any = ArchiveFlagsOld(dataflags_val)
        else:
            dataflags = ArchiveFlags(dataflags_val)

        if dataflags & dataflags.UsesAssetBundleEncryption:
            return _fallback_unity_load(UnityPy, bundle_path, fp)

        uses_block_align = False
        if version >= 7 or (vt[0] == 2019 and vt >= (2019, 4, 15)):
            reader.align_stream(16)
            uses_block_align = True

        start = reader.Position
        if dataflags & ArchiveFlags.BlocksInfoAtTheEnd:
            reader.Position = reader.Length - compressed_size
            blocks_info_bytes = reader.read_bytes(compressed_size)
            reader.Position = start
        else:
            blocks_info_bytes = reader.read_bytes(compressed_size)

        if isinstance(dataflags, ArchiveFlags) and (
            dataflags & ArchiveFlags.BlockInfoNeedPaddingAtStart
        ):
            reader.align_stream(16)
        data_offset = reader.Position

        info_ctype = int(dataflags) & 0x3F
        if info_ctype:
            decomp_fn = CompressionHelper.DECOMPRESSION_MAP.get(info_ctype)
            if decomp_fn is None:
                return _fallback_unity_load(UnityPy, bundle_path, fp)
            blocks_info_bytes = decomp_fn(blocks_info_bytes, uncompressed_size)

        bi_reader = EndianBinaryReader(blocks_info_bytes, offset=start)
        _uncompressed_hash = bi_reader.read_bytes(16)
        blocks_count = bi_reader.read_int()
        blocks = [
            (bi_reader.read_u_int(), bi_reader.read_u_int(), bi_reader.read_u_short())
            for _ in range(blocks_count)
        ]
        for _, _, bflg in blocks:
            if (int(bflg) & 0x3F) not in CompressionHelper.DECOMPRESSION_MAP:
                return _fallback_unity_load(UnityPy, bundle_path, fp)

        nodes_count = bi_reader.read_int()
        nodes = [
            (
                bi_reader.read_long(),
                bi_reader.read_long(),
                bi_reader.read_u_int(),
                bi_reader.read_string_to_null(),
            )
            for _ in range(nodes_count)
        ]

        u_offs: List[int] = []
        c_offs: List[int] = []
        u_sizes: List[int] = []
        c_sizes: List[int] = []
        b_flags: List[int] = []
        cur_u = 0
        cur_c = int(data_offset)
        for bu, bc, bflg in blocks:
            u_offs.append(cur_u)
            c_offs.append(cur_c)
            u_sizes.append(bu)
            c_sizes.append(bc)
            b_flags.append(bflg)
            cur_u += bu
            cur_c += bc

        env = Environment()
        bf = BundleFile.__new__(BundleFile)
        UnityBaseFile.__init__(bf, parent=env, name=bundle_path.name)
        bf.signature = signature
        bf.version = version
        bf.version_player = version_player
        bf.version_engine = version_engine
        bf.dataflags = dataflags
        bf.decryptor = None
        bf._uses_block_alignment = uses_block_align

        cdict: Dict[str, Any] = {}
        lazy_streams: List[LazyUnityFSStream] = []
        header_block_cache: "OrderedDict[int, bytes]" = OrderedDict()

        try:
            for n_off, n_sz, n_flg, n_path in nodes:
                is_res = n_path.lower().endswith((".ress", ".resource"))
                if is_res:
                    if not include_resources:
                        continue
                    stream = LazyUnityFSStream(
                        bundle_path,
                        u_offs,
                        c_offs,
                        u_sizes,
                        c_sizes,
                        b_flags,
                        n_off,
                        n_sz,
                        shield_info=shield_info,
                    )
                    nr = EndianBinaryReader(stream, offset=0)
                    nr.flags = n_flg
                    env.register_cab(n_path, nr)
                    bf.files[n_path] = nr
                    lazy_streams.append(stream)
                    continue

                if n_sz > cab_stream_threshold:
                    stream = LazyUnityFSStream(
                        bundle_path,
                        u_offs,
                        c_offs,
                        u_sizes,
                        c_sizes,
                        b_flags,
                        n_off,
                        n_sz,
                        shield_info=shield_info,
                    )
                    nr = EndianBinaryReader(stream, offset=0)
                    lazy_streams.append(stream)
                else:
                    cab_bytes = _read_unityfs_range(
                        fp,
                        u_offs,
                        c_offs,
                        u_sizes,
                        c_sizes,
                        b_flags,
                        n_off,
                        n_sz,
                        header_block_cache,
                        16,
                    )
                    nr = EndianBinaryReader(cab_bytes, offset=0)

                f = ImportHelper.parse_file(nr, bf, n_path, is_dependency=False)
                f.flags = n_flg
                env.register_cab(n_path, f)
                bf.files[n_path] = f
                if isinstance(f, SerializedFile):
                    f_cont = getattr(f, "container", None)
                    if hasattr(f_cont, "container_dict"):
                        cdict.update(f_cont.container_dict)
                    elif isinstance(f_cont, dict):
                        cdict.update(f_cont)
        except Exception:
            for st in lazy_streams:
                st.close_permanent()
            raise
        finally:
            header_block_cache.clear()

        env.files[bundle_path.name] = bf
        env._fast_container_dict = cdict
        env._fast_container_dict_ci = {str(k).lower(): v for k, v in cdict.items()}
        env._lazy_streams = lazy_streams
        env._is_shield = bool(shield_info[3])
        return env


def get_container_dict(env: Any) -> Dict[str, Any]:
    """返回 env 的 container 路径映射（优先使用惰性加载建立的快速字典）。"""
    fast = getattr(env, "_fast_container_dict", None)
    if isinstance(fast, dict) and fast:
        return fast
    return getattr(env, "container", None) or {}
