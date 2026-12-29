#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Unity `.bundle` 地图资源结构探测脚本（第一步：结构探测）
=====================================================
用途：
    使用 UnityPy 扫描指定的 .bundle 文件或目录，统计资源类型、Container 路径、
    MonoBehaviour / TextAsset / Texture2D / Sprite / GameObject 等核心对象的
    m_Name 与实际字段结构，为正式全量提取脚本提供准确的字段依据（零猜测）。

特性：
    1. 兼容 UnityPy 1.10+ 与 1.20+（自动适配 parse_as_dict/read_typetree 等 API）。
    2. MonoBehaviour 缺少 TypeTree 时不会盲目解析或报错崩溃，而是安全检测并输出
       raw_data 大小、MonoScript 引用信息与明确的补全方案（Assembly / TypeTree dump）。
    3. 自动对大型列表/字典做「首部示例 + 全列表键名并集」采样，既不刷屏也不漏掉可选字段。
    4. 同时输出控制台摘要与完整 UTF-8 JSON 报告（默认 probe_report.json），方便回传分析。
    5. 损坏/加密文件自动跳过并打印清晰错误与文件头十六进制诊断，绝不静默吞错。
"""

from __future__ import annotations

import argparse
import gzip
import inspect
import json
import re
import sys
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections import Counter, defaultdict
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

try:
    import bundle_io
except ImportError as exc:
    print(
        "[ERROR] 未找到同目录下的共享模块 bundle_io.py，请将仓库中的 bundle_io.py 与 probe_bundle.py 放在同一目录！\n"
        f"详细错误: {exc}",
        file=sys.stderr,
    )
    sys.exit(1)

# ========================== 配置区（直接修改或通过命令行参数覆盖） ==========================
TARGET_PATH = r"./bundles"  # 目标 .bundle 文件路径 或 包含 .bundle 的目录路径
TARGET_EXTENSIONS: Optional[Tuple[str, ...]] = (".bundle",)  # 目录扫描后缀；设为 None 表示扫全部文件
RECURSIVE = True  # 目录模式下是否递归扫描子目录
MAX_FILES: Optional[int] = 5  # 最多深度探测的文件数（防大量文件刷屏）；设为 None 或 --max-files 0 表示全量扫描
MAX_SAMPLES_PER_TYPE = 5  # 每种重点类型展示的示例对象数
MAX_CONTAINER_SAMPLES = 30  # 每个 bundle 展示的 container 路径示例数
MAX_WZJS_SAMPLES_PER_BUNDLE = 12  # 每个 bundle 展开解码的 .wzjson 示例上限
MAX_SPRITESHEET_SAMPLES_PER_BUNDLE = 6  # 每个 bundle 解析的 SpriteSheet 示例上限
MAX_LIST_SAMPLES = 2  # 数组字段完整展开的元素条数（其余元素仍会扫描键名并集）
MAX_DICT_KEYS = 40  # 单个字典最多展开的键数（超出时做摘要聚合，方便查看 WZ 节点树）
MAX_DEPTH = 8  # 嵌套结构最大展开深度
MAX_STR_LEN = 160  # 示例字符串截断长度
REPORT_OUTPUT_PATH: Optional[str] = "probe_report.json"  # 完整报告保存路径；设为 None 不落盘

# --- 可选：仅在需要 Unity CN 解密或非 WZJS MonoBehaviour 补全 TypeTree 时按需配置 ---
UNITY_CN_KEY: Optional[str] = None  # Unity CN 官方加密密钥（如有）
FALLBACK_UNITY_VERSION: Optional[str] = None  # 无法识别 Unity 版本时的回退版本，如 "2022.3.20f1"
DISABLE_TYPETREE_BOOST = False  # 若 UnityPy C 加速层闪退，可设为 True 改用纯 Python 解析
GAME_ROOT_DIR: Optional[str] = None  # 游戏根目录（含 GameAssembly.dll+global-metadata.dat 或 *_Data/Managed）
MANAGED_DLL_DIR: Optional[str] = None  # Managed DLL 目录 或 Il2CppDumper 导出的 DummyDll 目录
TYPETREE_JSON_PATH: Optional[str] = None  # 外部 typetree.json 路径（TypeTreeDumper / AssetStudio 等导出）
# ======================================================================================

BASE_MONOBEHAVIOUR_KEYS = {"m_GameObject", "m_Enabled", "m_Script", "m_Name"}
MINIMAP_HINTS = ("mini", "map", "thumb", "radar", "canvas", "world", "overview")
PRIORITY_PATH_HINTS = ("map", "string", "minimap", "mob", "npc", "field", "world", "local", "region", "town")
PRINTABLE_ASCII_RE = re.compile(rb"[\x20-\x7e]{4,}")


def configure_console_encoding() -> None:
    """尽量避免 Windows GBK 控制台输出 Unicode 时报错。"""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception as exc:
                print(f"[WARN] 控制台 UTF-8 重配置失败: {type(exc).__name__}: {exc}", file=sys.stderr)


def import_unitypy():
    """延迟导入 UnityPy，缺失时给出明确安装提示。"""
    try:
        import UnityPy  # type: ignore
    except ImportError as exc:
        print(
            "[ERROR] 未安装 UnityPy，请先执行：\n"
            "    py -m pip install UnityPy cryptography Pillow\n"
            f"详细错误: {exc}",
            file=sys.stderr,
        )
        sys.exit(1)
    return UnityPy


# ------------------------------ UnityPy 跨版本兼容封装 ------------------------------


def safe_peek_name(obj: Any) -> Optional[str]:
    """优先使用高速 peek_name() 读取对象名称。"""
    if hasattr(obj, "peek_name"):
        try:
            name = obj.peek_name()
            if name is not None:
                return str(name)
        except Exception:
            # 某些非 NamedObject 类型不支持 peek_name，回退到上层处理
            return None
    return None


def safe_parse_object(obj: Any, check_read: bool = True) -> Any:
    """兼容 UnityPy 1.20+ parse_as_object 与旧版 read。"""
    fn = getattr(obj, "parse_as_object", None) or getattr(obj, "read", None)
    if fn is None:
        raise AttributeError(f"{type(obj).__name__} 既无 parse_as_object 也无 read 方法")
    if not check_read:
        try:
            sig = inspect.signature(fn)
            if "check_read" in sig.parameters:
                return fn(check_read=False)
        except (TypeError, ValueError):
            pass
    return fn()


def safe_parse_dict(obj: Any, nodes: Any = None) -> Dict[str, Any]:
    """兼容 UnityPy 1.20+ parse_as_dict 与旧版 read_typetree。"""
    fn = getattr(obj, "parse_as_dict", None) or getattr(obj, "read_typetree", None)
    if fn is None:
        raise AttributeError(f"{type(obj).__name__} 既无 parse_as_dict 也无 read_typetree 方法")
    if nodes is not None:
        return fn(nodes)
    return fn()


def safe_get_raw_data(obj: Any) -> bytes:
    """安全获取对象原始字节。"""
    if hasattr(obj, "get_raw_data"):
        data = obj.get_raw_data()
        return bytes(data) if data is not None else b""
    raw = getattr(obj, "raw_data", None)
    if raw is not None:
        return bytes(raw)
    return b""


def get_pptr_ids(pptr: Any) -> Tuple[int, int]:
    """从 PPtr 对象或 dict 中提取 (file_id, path_id)。"""
    if pptr is None:
        return (0, 0)
    if isinstance(pptr, dict):
        fid = pptr.get("m_FileID", pptr.get("file_id", 0))
        pid = pptr.get("m_PathID", pptr.get("path_id", 0))
        return (int(fid or 0), int(pid or 0))
    fid = getattr(pptr, "file_id", getattr(pptr, "m_FileID", 0))
    pid = getattr(pptr, "path_id", getattr(pptr, "m_PathID", 0))
    return (int(fid or 0), int(pid or 0))


def deref_pptr(pptr: Any, fallback_assets_file: Any = None) -> Optional[Any]:
    """安全解引用 PPtr，返回目标 ObjectReader 或 None。"""
    if pptr is None:
        return None
    if hasattr(pptr, "deref"):
        try:
            return pptr.deref()
        except Exception:
            pass
    fid, pid = get_pptr_ids(pptr)
    if fid == 0 and pid != 0 and fallback_assets_file is not None:
        objects = getattr(fallback_assets_file, "objects", None)
        if isinstance(objects, dict):
            return objects.get(pid)
    return None


def get_serialized_file_externals(assets_file: Any) -> List[str]:
    """提取 SerializedFile 的外部依赖列表。"""
    result: List[str] = []
    externals = getattr(assets_file, "externals", None) or []
    for ext in externals:
        path = getattr(ext, "path", None) or getattr(ext, "name", None) or str(ext)
        result.append(str(path))
    return result


def has_embedded_typetree(obj: Any) -> Tuple[bool, Optional[int]]:
    """
    检查对象是否内嵌 TypeTree。
    返回: (has_typetree, node_or_child_count)
    """
    st = getattr(obj, "serialized_type", None)
    if st is None:
        return (False, None)
    node = getattr(st, "node", None)
    if node is not None:
        children = getattr(node, "m_Children", None) or getattr(node, "children", None)
        return (True, len(children) if children is not None else 1)
    nodes = getattr(st, "nodes", None)
    if nodes:
        return (True, len(nodes))
    return (False, 0)


# ------------------------------ 通用结构与格式摘要器 ------------------------------


def json_safe(val: Any) -> Any:
    """将任意 Python/UnityPy 对象转为可 JSON 序列化的安全值。"""
    if val is None or isinstance(val, (bool, int, float)):
        return val
    if isinstance(val, str):
        return val
    if isinstance(val, (bytes, bytearray, memoryview)):
        b = bytes(val)
        return f"<bytes len={len(b)} head={b[:16].hex()}>"
    if isinstance(val, dict):
        return {str(k): json_safe(v) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [json_safe(x) for x in val]
    # 兜底：PPtr 或 UnityPy 对象
    if hasattr(val, "m_FileID") or hasattr(val, "m_PathID") or hasattr(val, "path_id"):
        fid, pid = get_pptr_ids(val)
        return {"m_FileID": fid, "m_PathID": pid}
    return repr(val)


def is_pptr_dict(d: Dict[str, Any]) -> bool:
    return set(d.keys()) == {"m_FileID", "m_PathID"}


def describe_pptr_ref(
    fid: int,
    pid: int,
    assets_file: Any,
    obj_index: Dict[Tuple[int, int], Dict[str, Any]],
) -> Optional[str]:
    """为 PPtr 提供人类可读的目标引用注释。"""
    if pid == 0 and fid == 0:
        return None
    if fid == 0 and assets_file is not None:
        meta = obj_index.get((id(assets_file), pid))
        if meta:
            name_part = f"('{meta['name']}')" if meta.get("name") else ""
            return f"{meta['type']}{name_part}"
        return f"unresolved_local(path_id={pid})"
    externals = get_serialized_file_externals(assets_file) if assets_file is not None else []
    ext_name = externals[fid - 1] if 0 < fid <= len(externals) else f"external#{fid}"
    return f"external[{ext_name}] path_id={pid}"


def summarize_structure(
    value: Any,
    *,
    assets_file: Any = None,
    obj_index: Optional[Dict[Tuple[int, int], Dict[str, Any]]] = None,
    depth: int = 0,
    max_depth: int = MAX_DEPTH,
    max_list_samples: int = MAX_LIST_SAMPLES,
    max_dict_keys: int = MAX_DICT_KEYS,
    max_str_len: int = MAX_STR_LEN,
) -> Any:
    """
    递归摘要复杂字典/列表结构：
    - 保留完整字段名和原始值类型；
    - 对大列表展示前 max_list_samples 项 + 扫描全列表收集「键名并集」及额外键示例，避免漏掉可选字段；
    - 对超宽字典（如按 ID 索引的大表）保留前若干项 + 键名/子键并集摘要；
    - 对 PPtr 附加目标类型与名称提示。
    """
    if depth >= max_depth:
        if isinstance(value, dict):
            return f"<dict keys={len(value)} sample_keys={list(value.keys())[:8]}>"
        if isinstance(value, (list, tuple)):
            return f"<list len={len(value)}>"
        return json_safe(value)

    if value is None or isinstance(value, (bool, int, float)):
        return value

    if isinstance(value, str):
        if len(value) > max_str_len:
            return f"{value[:max_str_len]}... <str len={len(value)}>"
        return value

    if isinstance(value, (bytes, bytearray, memoryview)):
        b = bytes(value)
        return f"<bytes len={len(b)} head_hex={b[:24].hex()}>"

    if isinstance(value, dict):
        if is_pptr_dict(value) and obj_index is not None:
            fid, pid = get_pptr_ids(value)
            out: Dict[str, Any] = {"m_FileID": fid, "m_PathID": pid}
            ref = describe_pptr_ref(fid, pid, assets_file, obj_index)
            if ref:
                out["_ref"] = ref
            return out

        items = list(value.items())
        if len(items) <= max_dict_keys:
            return {
                str(k): summarize_structure(
                    v,
                    assets_file=assets_file,
                    obj_index=obj_index,
                    depth=depth + 1,
                    max_depth=max_depth,
                    max_list_samples=max_list_samples,
                    max_dict_keys=max_dict_keys,
                    max_str_len=max_str_len,
                )
                for k, v in items
            }

        # 超宽字典（例如 map_id -> {...} 或 foothold_id -> {...}）
        sampled: Dict[str, Any] = {}
        for k, v in items[: max(3, max_list_samples)]:
            sampled[str(k)] = summarize_structure(
                v,
                assets_file=assets_file,
                obj_index=obj_index,
                depth=depth + 1,
                max_depth=max_depth,
                max_list_samples=max_list_samples,
                max_dict_keys=max_dict_keys,
                max_str_len=max_str_len,
            )
        union_subkeys: Dict[str, str] = {}
        val_types = Counter()
        for _, v in items:
            val_types[type(v).__name__] += 1
            if isinstance(v, dict):
                for sk, sv in v.items():
                    sk_s = str(sk)
                    if sk_s not in union_subkeys:
                        union_subkeys[sk_s] = type(sv).__name__
        sampled["_dict_summary"] = {
            "total_keys": len(items),
            "sample_keys": [str(k) for k, _ in items[:10]],
            "value_types": dict(val_types),
            "union_child_keys": union_subkeys if union_subkeys else None,
        }
        return sampled

    if isinstance(value, (list, tuple)):
        total = len(value)
        if total == 0:
            return []
        # 检查是否为大数值/字节数组（如顶点/像素/网格数据）
        if total > 16 and all(isinstance(x, (int, float, bool)) for x in value[:16]):
            elem_types = sorted({type(x).__name__ for x in value[:64]})
            return {
                "_primitive_list": True,
                "len": total,
                "elem_types": elem_types,
                "head": list(value[:6]),
            }

        shown = [
            summarize_structure(
                elem,
                assets_file=assets_file,
                obj_index=obj_index,
                depth=depth + 1,
                max_depth=max_depth,
                max_list_samples=max_list_samples,
                max_dict_keys=max_dict_keys,
                max_str_len=max_str_len,
            )
            for elem in value[:max_list_samples]
        ]
        if total <= max_list_samples:
            return shown

        # 扫描整个列表，收集元素类型和 dict 键名并集，确保不漏掉后面元素才出现的可选字段
        elem_type_counts = Counter()
        shown_keys: set = set()
        for elem in value[:max_list_samples]:
            if isinstance(elem, dict):
                shown_keys.update(str(k) for k in elem.keys())

        all_dict_keys: Dict[str, str] = {}
        extra_key_examples: Dict[str, Any] = {}
        for elem in value:
            elem_type_counts[type(elem).__name__] += 1
            if isinstance(elem, dict):
                for k, v in elem.items():
                    ks = str(k)
                    if ks not in all_dict_keys:
                        all_dict_keys[ks] = type(v).__name__
                    if ks not in shown_keys and ks not in extra_key_examples and v not in (None, "", [], {}):
                        extra_key_examples[ks] = summarize_structure(
                            v,
                            assets_file=assets_file,
                            obj_index=obj_index,
                            depth=depth + 2,
                            max_depth=max_depth,
                            max_list_samples=1,
                            max_dict_keys=20,
                            max_str_len=80,
                        )

        summary_entry: Dict[str, Any] = {
            "_list_summary": {
                "total_len": total,
                "shown": max_list_samples,
                "elem_types": dict(elem_type_counts),
            }
        }
        if all_dict_keys:
            summary_entry["_list_summary"]["all_keys_union"] = all_dict_keys
        if extra_key_examples:
            summary_entry["_list_summary"]["extra_keys_seen_later_examples"] = extra_key_examples
        return shown + [summary_entry]

    return json_safe(value)


def extract_ascii_hints(data: bytes, limit: int = 15) -> List[str]:
    """从原始二进制中提取若干可读 ASCII 片段，仅用于辅助诊断（不做结构体猜测）。"""
    hints: List[str] = []
    seen = set()
    for match in PRINTABLE_ASCII_RE.finditer(data[:8192]):
        s = match.group(0).decode("ascii", errors="ignore").strip()
        if len(s) >= 4 and s not in seen:
            seen.add(s)
            hints.append(s[:80])
            if len(hints) >= limit:
                break
    return hints


# ------------------------------ 外部 TypeTree 加载（可选） ------------------------------


def load_external_typetree_json(path_str: Optional[str]) -> Optional[Dict[str, Any]]:
    if not path_str:
        return None
    p = Path(path_str)
    if not p.is_file():
        print(f"[WARN] TYPETREE_JSON_PATH 不存在: {p}", file=sys.stderr)
        return None
    with p.open("r", encoding="utf-8") as f:
        data = json.load(f)
    print(f"[INFO] 已加载外部 typetree.json: {p}")
    return data


def lookup_typetree_nodes(
    typetree_db: Optional[Dict[str, Any]],
    assembly: str,
    namespace: str,
    class_name: str,
) -> Any:
    """尝试兼容多种 typetree.json 常见键结构。"""
    if not typetree_db or not class_name:
        return None
    full_name = f"{namespace}.{class_name}" if namespace else class_name
    asm_candidates = [assembly]
    if assembly.endswith(".dll"):
        asm_candidates.append(assembly[:-4])
    elif assembly:
        asm_candidates.append(f"{assembly}.dll")

    for asm in asm_candidates:
        bucket = typetree_db.get(asm)
        if isinstance(bucket, dict):
            if full_name in bucket:
                return bucket[full_name]
            if class_name in bucket:
                return bucket[class_name]

    if full_name in typetree_db:
        return typetree_db[full_name]
    if class_name in typetree_db:
        return typetree_db[class_name]
    return None


def attach_typetree_generator(
    UnityPy: Any,
    env: Any,
    unity_version: Optional[str],
    game_root_dir: Optional[str],
    managed_dll_dir: Optional[str],
) -> Tuple[bool, Optional[str]]:
    """如果用户配置了游戏根目录或 DLL 目录，则挂载 UnityPy TypeTreeGenerator。"""
    if not game_root_dir and not managed_dll_dir:
        return (False, None)
    try:
        from UnityPy.helpers.TypeTreeGenerator import TypeTreeGenerator  # type: ignore
    except ImportError as exc:
        return (
            False,
            f"已配置 Assembly 目录，但无法导入 TypeTreeGenerator（请执行 pip install TypeTreeGeneratorAPI）: {exc}",
        )

    ver = unity_version or FALLBACK_UNITY_VERSION
    if not ver:
        return (
            False,
            "无法自动识别 Unity 版本，请在顶部配置 FALLBACK_UNITY_VERSION 后重试 TypeTreeGenerator。",
        )

    try:
        gen = TypeTreeGenerator(ver)
        if game_root_dir:
            gen.load_local_game(game_root_dir)
        elif managed_dll_dir:
            gen.load_local_dll_folder(managed_dll_dir)
        env.typetree_generator = gen
        return (True, None)
    except Exception as exc:
        return (False, f"初始化 TypeTreeGenerator 失败: {type(exc).__name__}: {exc}")


# ------------------------------ 各类 Unity 对象探测 ------------------------------


def inspect_text_asset(obj: Any, container_path: Optional[str]) -> Dict[str, Any]:
    """探测 TextAsset：识别压缩、JSON、XML、纯文本或二进制格式并展示结构。"""
    inst = safe_parse_object(obj)
    name = getattr(inst, "m_Name", None) or getattr(inst, "name", None) or safe_peek_name(obj) or ""

    # 兼容新版 m_Script (str + surrogateescape) 与旧版 script (bytes) / text (str)
    if hasattr(inst, "m_Script"):
        raw_str = inst.m_Script
        raw_bytes = raw_str.encode("utf-8", "surrogateescape") if isinstance(raw_str, str) else bytes(raw_str or b"")
    elif hasattr(inst, "script"):
        raw_bytes = bytes(inst.script or b"")
    elif hasattr(inst, "text"):
        raw_bytes = str(inst.text or "").encode("utf-8", "replace")
    else:
        raw_bytes = safe_get_raw_data(obj)

    info: Dict[str, Any] = {
        "path_id": getattr(obj, "path_id", None),
        "m_Name": name,
        "container_path": container_path,
        "byte_size": len(raw_bytes),
        "head_hex": raw_bytes[:24].hex(),
    }

    payload = raw_bytes
    compression = None
    if raw_bytes.startswith(b"\x1f\x8b"):
        compression = "gzip"
        try:
            payload = gzip.decompress(raw_bytes)
            info["decompressed_size"] = len(payload)
        except Exception as exc:
            info["decompress_error"] = f"{type(exc).__name__}: {exc}"
    elif len(raw_bytes) >= 2 and raw_bytes[:2] in (b"\x78\x01", b"\x78\x9c", b"\x78\xda"):
        compression = "zlib"
        try:
            payload = zlib.decompress(raw_bytes)
            info["decompressed_size"] = len(payload)
        except Exception as exc:
            info["decompress_error"] = f"{type(exc).__name__}: {exc}"
    elif raw_bytes.startswith(b"PK\x03\x04"):
        compression = "zip"
        try:
            with zipfile.ZipFile(BytesIO(raw_bytes)) as zf:
                info["zip_entries"] = zf.namelist()[:20]
        except Exception as exc:
            info["zip_error"] = f"{type(exc).__name__}: {exc}"
    elif raw_bytes.startswith(b"\x28\xb5\x2f\xfd"):
        compression = "zstd"
    elif raw_bytes.startswith(b"\x04\x22\x4d\x18"):
        compression = "lz4"

    if compression:
        info["compression"] = compression
        if compression in ("zip", "zstd", "lz4"):
            info["detected_format"] = f"compressed:{compression}"
            return info

    # 尝试按 UTF-8 解码
    try:
        text = payload.decode("utf-8-sig")
    except UnicodeDecodeError:
        info["detected_format"] = "binary"
        info["ascii_hints"] = extract_ascii_hints(payload)
        return info

    stripped = text.lstrip()
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            parsed = json.loads(stripped)
            info["detected_format"] = "json"
            info["structure"] = summarize_structure(parsed)
            return info
        except json.JSONDecodeError as exc:
            info["json_parse_note"] = f"看起来像 JSON 但解析失败: {exc}"

    if stripped.startswith("<"):
        try:
            root = ET.fromstring(stripped)
            child_tags = Counter(child.tag for child in root)
            info["detected_format"] = "xml"
            info["xml_root_tag"] = root.tag
            info["xml_root_attrib"] = dict(root.attrib)
            info["xml_child_tags"] = dict(child_tags)
            info["preview_lines"] = text.splitlines()[:25]
            return info
        except ET.ParseError as exc:
            info["xml_parse_note"] = f"看起来像 XML 但解析失败: {exc}"

    # 判断是否为纯文本（不可打印控制字符占比低）
    sample = text[:2000]
    non_printable = sum(1 for ch in sample if ord(ch) < 32 and ch not in ("\r", "\n", "\t"))
    if sample and (non_printable / len(sample)) > 0.15:
        info["detected_format"] = "binary_utf8_coincidental"
        info["ascii_hints"] = extract_ascii_hints(payload)
    else:
        info["detected_format"] = "text"
        lines = text.splitlines()
        info["line_count"] = len(lines)
        info["preview_lines"] = lines[:20]
    return info


def inspect_monobehaviour(
    obj: Any,
    container_path: Optional[str],
    obj_index: Dict[Tuple[int, int], Dict[str, Any]],
    typetree_db: Optional[Dict[str, Any]],
    has_generator: bool,
) -> Dict[str, Any]:
    """
    探测 MonoBehaviour：
    - 优先读取 TypeTree（内嵌 / TypeTreeGenerator / 外部 typetree.json）；
    - 若读不出 TypeTree 或仅读出 4 个基础头字段但 raw_data 仍有未解析字节，
      标记为 NO_TYPETREE_RAW_ONLY，记录 MonoScript 引用与 raw_data 信息，不盲目硬解。
    """
    assets_file = getattr(obj, "assets_file", None)
    embedded_tt, tt_child_count = has_embedded_typetree(obj)
    raw_bytes = safe_get_raw_data(obj)
    raw_size = len(raw_bytes)

    info: Dict[str, Any] = {
        "path_id": getattr(obj, "path_id", None),
        "container_path": container_path,
        "m_Name": safe_peek_name(obj) or "",
        "has_embedded_typetree": embedded_tt,
        "typetree_node_count": tt_child_count,
        "raw_size": raw_size,
        "script": None,
        "game_object": None,
        "status": "UNKNOWN",
    }

    # 第一步：用 check_read=False 安全读取基础头，提取 m_Name / m_GameObject / m_Script
    script_asm = ""
    script_ns = ""
    script_cls = ""
    try:
        base_inst = safe_parse_object(obj, check_read=False)
        inst_name = getattr(base_inst, "m_Name", None) or getattr(base_inst, "name", None)
        if inst_name:
            info["m_Name"] = str(inst_name)

        go_pptr = getattr(base_inst, "m_GameObject", None)
        if go_pptr is not None:
            go_fid, go_pid = get_pptr_ids(go_pptr)
            if go_pid != 0 or go_fid != 0:
                info["game_object"] = {
                    "m_FileID": go_fid,
                    "m_PathID": go_pid,
                    "ref": describe_pptr_ref(go_fid, go_pid, assets_file, obj_index),
                }
            else:
                info["is_scriptable_object"] = True

        script_pptr = getattr(base_inst, "m_Script", None)
        if script_pptr is not None:
            s_fid, s_pid = get_pptr_ids(script_pptr)
            script_info: Dict[str, Any] = {
                "m_FileID": s_fid,
                "m_PathID": s_pid,
                "ref": describe_pptr_ref(s_fid, s_pid, assets_file, obj_index),
            }
            script_reader = deref_pptr(script_pptr, assets_file)
            if script_reader is not None:
                try:
                    s_dict = safe_parse_dict(script_reader)
                    script_asm = str(s_dict.get("m_AssemblyName", "") or "")
                    script_ns = str(s_dict.get("m_Namespace", "") or "")
                    script_cls = str(s_dict.get("m_ClassName", "") or "")
                    script_info["m_AssemblyName"] = script_asm
                    script_info["m_Namespace"] = script_ns
                    script_info["m_ClassName"] = script_cls
                except Exception as exc:
                    script_info["script_read_error"] = f"{type(exc).__name__}: {exc}"
            info["script"] = script_info
    except Exception as exc:
        info["base_header_read_error"] = f"{type(exc).__name__}: {exc}"

    # 第二步：尝试解析完整 TypeTree
    custom_nodes = None
    if not embedded_tt and not has_generator and typetree_db is not None and script_cls:
        custom_nodes = lookup_typetree_nodes(typetree_db, script_asm, script_ns, script_cls)

    can_attempt_full_parse = embedded_tt or has_generator or (custom_nodes is not None)
    if not can_attempt_full_parse:
        info["status"] = "NO_TYPETREE_RAW_ONLY"
        info["reason"] = "该 MonoBehaviour 未内嵌 TypeTree，且未配置外部 Assembly / typetree.json"
        info["raw_head_hex"] = raw_bytes[:64].hex()
        info["raw_ascii_hints"] = extract_ascii_hints(raw_bytes)
        return info

    try:
        tree = safe_parse_dict(obj, nodes=custom_nodes)
    except Exception as exc:
        info["status"] = "NO_TYPETREE_RAW_ONLY"
        info["reason"] = f"TypeTree 解析失败 ({type(exc).__name__}: {exc})"
        info["raw_head_hex"] = raw_bytes[:64].hex()
        info["raw_ascii_hints"] = extract_ascii_hints(raw_bytes)
        return info

    if isinstance(tree, dict) and tree.get("m_Name") and not info["m_Name"]:
        info["m_Name"] = str(tree["m_Name"])

    custom_keys = [k for k in tree.keys() if k not in BASE_MONOBEHAVIOUR_KEYS] if isinstance(tree, dict) else []

    # 校验：若仅读出基础 4 字段，但 raw_data 明显还有剩余未读字节，说明缺少派生类 TypeTree
    name_bytes_len = len(info["m_Name"].encode("utf-8", errors="ignore"))
    aligned_name_len = ((name_bytes_len + 3) // 4) * 4
    approx_base_header_bytes = 32 + aligned_name_len
    if not custom_keys and raw_size > approx_base_header_bytes + 8:
        info["status"] = "NO_TYPETREE_RAW_ONLY"
        info["reason"] = (
            f"仅解析出基础头字段 {sorted(tree.keys())}，但 raw_size={raw_size} bytes "
            f"明显大于基础头（约 {approx_base_header_bytes} bytes），疑似缺少派生类 TypeTree"
        )
        info["raw_head_hex"] = raw_bytes[:64].hex()
        info["raw_ascii_hints"] = extract_ascii_hints(raw_bytes)
        return info

    info["status"] = "PARSED_OK" if custom_keys else "PARSED_OK_NO_CUSTOM_FIELDS"
    info["top_level_keys"] = list(tree.keys()) if isinstance(tree, dict) else []
    info["custom_keys"] = custom_keys
    info["structure"] = summarize_structure(tree, assets_file=assets_file, obj_index=obj_index)
    return info


def inspect_texture2d(obj: Any, container_path: Optional[str]) -> Dict[str, Any]:
    """探测 Texture2D 元信息（不解码像素以保证速度）。"""
    d = safe_parse_dict(obj)
    name = str(d.get("m_Name", "") or safe_peek_name(obj) or "")
    fmt = d.get("m_TextureFormat")
    return {
        "path_id": getattr(obj, "path_id", None),
        "m_Name": name,
        "container_path": container_path,
        "width": d.get("m_Width"),
        "height": d.get("m_Height"),
        "texture_format": fmt,
        "mipmap_count": d.get("m_MipCount"),
        "is_minimap_candidate": any(h in f"{name} {container_path or ''}".lower() for h in MINIMAP_HINTS),
    }


def inspect_sprite(
    obj: Any,
    container_path: Optional[str],
    obj_index: Dict[Tuple[int, int], Dict[str, Any]],
) -> Dict[str, Any]:
    """探测 Sprite 尺寸、像素比例与关联 Texture2D。"""
    assets_file = getattr(obj, "assets_file", None)
    d = safe_parse_dict(obj)
    name = str(d.get("m_Name", "") or safe_peek_name(obj) or "")
    rd = d.get("m_RD") or {}
    tex_pptr = rd.get("texture")
    tex_ref = None
    if isinstance(tex_pptr, dict):
        fid, pid = get_pptr_ids(tex_pptr)
        tex_ref = {
            "m_FileID": fid,
            "m_PathID": pid,
            "ref": describe_pptr_ref(fid, pid, assets_file, obj_index),
        }
    return {
        "path_id": getattr(obj, "path_id", None),
        "m_Name": name,
        "container_path": container_path,
        "rect": d.get("m_Rect"),
        "pixels_to_units": d.get("m_PixelsToUnits"),
        "pivot": d.get("m_Pivot"),
        "texture": tex_ref,
        "is_minimap_candidate": any(h in f"{name} {container_path or ''}".lower() for h in MINIMAP_HINTS),
    }


def inspect_gameobject_hierarchy(
    go_objs: List[Any],
    transform_objs: List[Any],
    obj_index: Dict[Tuple[int, int], Dict[str, Any]],
    container_map: Dict[Tuple[int, int], List[str]],
    max_samples: int,
) -> Dict[str, Any]:
    """探测 GameObject 示例、挂载组件以及浅层父子层级树。"""
    sample_gameobjects: List[Dict[str, Any]] = []
    go_components: Dict[Tuple[int, int], List[str]] = {}
    go_names: Dict[Tuple[int, int], str] = {}

    # 为避免超大场景卡顿，层级树最多扫描前 600 个 GameObject / Transform
    scan_limit = 600
    for idx, obj in enumerate(go_objs[:scan_limit]):
        assets_file = getattr(obj, "assets_file", None)
        key = (id(assets_file), getattr(obj, "path_id", 0))
        try:
            d = safe_parse_dict(obj)
        except Exception as exc:
            if idx < max_samples:
                sample_gameobjects.append(
                    {"path_id": getattr(obj, "path_id", None), "error": f"{type(exc).__name__}: {exc}"}
                )
            continue

        name = str(d.get("m_Name", "") or "")
        go_names[key] = name
        comps_raw = d.get("m_Component") or d.get("m_Components") or []
        comp_labels: List[str] = []
        for entry in comps_raw:
            pptr = None
            if isinstance(entry, dict):
                pptr = entry.get("component") or entry.get("second") or entry
            elif isinstance(entry, (list, tuple)) and len(entry) == 2:
                pptr = entry[1]
            if pptr is not None:
                fid, pid = get_pptr_ids(pptr)
                ref = describe_pptr_ref(fid, pid, assets_file, obj_index)
                comp_labels.append(ref or f"PPtr({fid}, {pid})")
        go_components[key] = comp_labels

        if idx < max_samples:
            cpaths = container_map.get(key)
            sample_gameobjects.append(
                {
                    "path_id": getattr(obj, "path_id", None),
                    "m_Name": name,
                    "container_path": cpaths[0] if cpaths else None,
                    "is_active": d.get("m_IsActive"),
                    "layer": d.get("m_Layer"),
                    "tag": d.get("m_Tag"),
                    "components": comp_labels,
                }
            )

    # 构建 Transform 父子层级（最多 3 层，展示前 15 个根节点）
    tf_to_go: Dict[Tuple[int, int], Tuple[int, int]] = {}
    tf_children: Dict[Tuple[int, int], List[Tuple[int, int]]] = {}
    tf_pos: Dict[Tuple[int, int], Any] = {}
    root_tfs: List[Tuple[int, int]] = []

    for obj in transform_objs[:scan_limit]:
        assets_file = getattr(obj, "assets_file", None)
        tf_key = (id(assets_file), getattr(obj, "path_id", 0))
        try:
            d = safe_parse_dict(obj)
        except Exception:
            continue
        go_fid, go_pid = get_pptr_ids(d.get("m_GameObject"))
        if go_fid == 0 and go_pid != 0:
            tf_to_go[tf_key] = (id(assets_file), go_pid)
        tf_pos[tf_key] = d.get("m_LocalPosition")

        father_fid, father_pid = get_pptr_ids(d.get("m_Father"))
        if father_pid == 0:
            root_tfs.append(tf_key)

        children_keys: List[Tuple[int, int]] = []
        for ch in d.get("m_Children") or []:
            cfid, cpid = get_pptr_ids(ch)
            if cfid == 0 and cpid != 0:
                children_keys.append((id(assets_file), cpid))
        tf_children[tf_key] = children_keys

    def build_tree_node(tf_key: Tuple[int, int], depth: int) -> Dict[str, Any]:
        go_key = tf_to_go.get(tf_key)
        node: Dict[str, Any] = {
            "name": go_names.get(go_key, f"<GO path_id={go_key[1] if go_key else '?'}>"),
            "local_pos": tf_pos.get(tf_key),
            "components": go_components.get(go_key, []) if go_key else [],
        }
        kids = tf_children.get(tf_key, [])
        if kids:
            if depth < 2:
                node["children"] = [build_tree_node(ck, depth + 1) for ck in kids[:8]]
                if len(kids) > 8:
                    node["children_truncated"] = f"... 共 {len(kids)} 个子节点"
            else:
                node["child_count"] = len(kids)
        return node

    hierarchy_preview = [build_tree_node(rk, 0) for rk in root_tfs[:10]]
    return {
        "total_count": len(go_objs),
        "scanned_for_tree": min(len(go_objs), scan_limit),
        "samples": sample_gameobjects,
        "root_hierarchy_preview": hierarchy_preview,
    }


# ------------------------------ 单个 Bundle 探测主流程 ------------------------------


def diagnose_raw_file_header(file_path: Path) -> Dict[str, Any]:
    """读取文件头/尾并诊断自定义偏移、XOR/加密或非标准 UnityFS 封装。"""
    file_size = file_path.stat().st_size
    diag: Dict[str, Any] = {"file_size": file_size}
    with file_path.open("rb") as f:
        head = f.read(65536)
        if file_size > 32:
            f.seek(max(0, file_size - 32))
            tail = f.read(32)
        else:
            tail = head[-32:]

    first64 = head[:64]
    diag["head_64_hex"] = first64.hex()
    diag["head_64_ascii"] = "".join(chr(b) if 32 <= b < 127 else "." for b in first64)
    diag["tail_32_hex"] = tail.hex()

    # 检查标准 Unity 签名（头部或前 64KB 内偏移处）
    found_sig = None
    found_offset = -1
    for sig in (b"UnityFS", b"UnityWeb", b"UnityRaw"):
        pos = head.find(sig)
        if pos >= 0 and (found_offset < 0 or pos < found_offset):
            found_sig = sig.decode("ascii")
            found_offset = pos

    if found_offset == 0:
        diag["unity_signature"] = found_sig
        diag["unityfs_offset"] = 0
        diag["hint"] = (
            f"文件头是标准 {found_sig}，但 UnityPy 未解析出任何对象或报错："
            "可能是 Unity CN 加密（需配置 UNITY_CN_KEY）、自定义块压缩算法、修改了 bundle 版本头，或文件为空/损坏。"
        )
        return diag

    if found_offset > 0:
        diag["unity_signature"] = found_sig
        diag["unityfs_offset"] = found_offset
        prefix = head[:found_offset]
        diag["prefix_hex"] = prefix[:64].hex()
        diag["prefix_ascii"] = "".join(chr(b) if 32 <= b < 127 else "." for b in prefix[:64])
        diag["hint"] = (
            f"在偏移 {found_offset} 字节处发现了 '{found_sig}' 签名！说明该文件前部被加了 {found_offset} 字节自定义头。"
        )
        return diag

    # 未找到明文 UnityFS：补充 XOR 特征与常见格式魔数诊断
    if len(head) >= 8:
        target_sig = b"UnityFS\x00"
        xor8 = bytes(a ^ b for a, b in zip(head[:8], target_sig))
        diag["xor_vs_unityfs_hex"] = xor8.hex()
        diag["xor_vs_unityfs_ascii"] = "".join(chr(b) if 32 <= b < 127 else "." for b in xor8)
        if len(set(xor8)) == 1:
            diag["suspected_single_byte_xor"] = xor8[0]

    magic_hint = None
    if head.startswith(b"\x1f\x8b"):
        magic_hint = "gzip 压缩流 (1f 8b)"
    elif len(head) >= 2 and head[:2] in (b"\x78\x01", b"\x78\x9c", b"\x78\xda"):
        magic_hint = "zlib 压缩流 (78 xx)"
    elif head.startswith(b"PK\x03\x04"):
        magic_hint = "ZIP 压缩包 (PK..)"
    elif head.startswith(b"\x28\xb5\x2f\xfd"):
        magic_hint = "Zstandard 压缩流"
    elif head.startswith(b"\x89PNG\r\n\x1a\n"):
        magic_hint = "PNG 图片文件"
    elif head.lstrip().startswith((b"{", b"[")):
        magic_hint = "明文 JSON 文本"

    if magic_hint:
        diag["detected_magic"] = magic_hint
        diag["hint"] = f"文件头不是 UnityFS，检测到 {magic_hint}。"
    elif "suspected_single_byte_xor" in diag:
        k = diag["suspected_single_byte_xor"]
        diag["hint"] = (
            f"前 8 字节与 'UnityFS\\0' 异或得到固定单字节 0x{k:02x}，疑似单字节 XOR 加密！"
        )
    else:
        diag["hint"] = (
            "前 64KB 未找到 'UnityFS' 签名：该 .bundle 很可能经过自定义加密/XOR/AES 混淆（例如自定义 AssetBundle 流解密），"
            "请结合 head_64_hex 与 xor_vs_unityfs_ascii 进一步分析。"
        )
    return diag


def _norm_container_parts(cpath: str) -> List[str]:
    clean = str(cpath).replace("\\", "/").strip("/")
    parts = [p for p in clean.split("/") if p]
    if parts and parts[0].lower() == "assets":
        parts = parts[1:]
    return parts


def _folder_prefix(cpath: str, depth: int = 2) -> str:
    parts = _norm_container_parts(cpath)
    dirs = parts[:-1] if len(parts) > 1 else parts
    return "/".join(dirs[:depth]).lower() if dirs else "<root>"


def _path_priority_score(text: str) -> Tuple[int, str]:
    low = text.lower()
    if "minimap" in low:
        return (0, low)
    if "string" in low or "local" in low:
        return (1, low)
    if "map" in low or "field" in low or "world" in low:
        return (2, low)
    if "mob" in low or "npc" in low:
        return (3, low)
    if any(h in low for h in PRIORITY_PATH_HINTS):
        return (4, low)
    return (5, low)


def build_container_maps(
    env: Any,
) -> Tuple[
    Dict[Tuple[int, int], List[str]],
    List[Dict[str, Any]],
    Dict[str, int],
    Dict[str, int],
    Dict[str, int],
    List[Tuple[str, Any, Any, Optional[int], str]],
]:
    """
    构建容器路径索引与目录前缀/后缀统计。
    返回: (by_obj_key, samples, ext_counts, prefix2_counts, prefix3_counts, entries)
    """
    by_obj_key: Dict[Tuple[int, int], List[str]] = defaultdict(list)
    ext_counts: Counter = Counter()
    prefix2_counts: Counter = Counter()
    prefix3_counts: Counter = Counter()
    entries: List[Tuple[str, Any, Any, Optional[int], str]] = []

    container = bundle_io.get_container_dict(env)
    for cpath_raw, item in container.items():
        cpath = str(cpath_raw)
        reader = item
        if hasattr(item, "deref"):
            try:
                reader = item.deref()
            except Exception:
                reader = item
        af = getattr(reader, "assets_file", None) or getattr(reader, "assetsfile", None)
        pid = getattr(reader, "path_id", None)
        if pid is None:
            pid = getattr(reader, "m_PathID", None)
        tname = getattr(getattr(reader, "type", None), "name", None) or getattr(
            getattr(item, "type", None), "name", "Unknown"
        )
        if af is not None and pid is not None:
            by_obj_key[(id(af), int(pid))].append(cpath)

        suf = Path(cpath).suffix.lower() or "<无后缀>"
        ext_counts[suf] += 1
        prefix2_counts[_folder_prefix(cpath, 2)] += 1
        prefix3_counts[_folder_prefix(cpath, 3)] += 1
        entries.append((cpath, reader, af, int(pid) if pid is not None else None, str(tname)))

    # 优先挑选代表性且覆盖不同前缀的 container 路径示例
    samples: List[Dict[str, Any]] = []
    seen_prefix_samples: Counter = Counter()
    prioritized = sorted(entries, key=lambda e: _path_priority_score(e[0]))
    for cpath, _, _, pid, tname in prioritized:
        p3 = _folder_prefix(cpath, 3)
        if seen_prefix_samples[p3] < 3:
            seen_prefix_samples[p3] += 1
            samples.append({"path": cpath, "type": tname, "path_id": pid})
            if len(samples) >= MAX_CONTAINER_SAMPLES:
                break

    return (
        by_obj_key,
        samples,
        dict(ext_counts.most_common(30)),
        dict(prefix2_counts.most_common(50)),
        dict(prefix3_counts.most_common(80)),
        entries,
    )


def probe_wzjs_assets(
    container_entries: List[Tuple[str, Any, Any, Optional[int], str]],
    mb_objs: List[Any],
    container_map: Dict[Tuple[int, int], List[str]],
) -> Tuple[Dict[str, Any], Set[Tuple[int, int]]]:
    """
    探测 `.wzjson` / `WZJS` v5/v6 二进制节点树资源：
    - 按目录前缀分组统计；
    - 优先采样 map / string / minimap / mob / npc 等路径；
    - 对 map 目录优先挑选较大（内容更完整）与典型样本，避免只抽到空地图；
    - 解码后输出带键名并集摘要的真实结构。
    """
    wzjs_entries: List[Tuple[str, Any, Any, Optional[int]]] = []
    handled_keys: Set[Tuple[int, int]] = set()
    by_prefix: Dict[str, List[Tuple[str, Any, Any, Optional[int]]]] = defaultdict(list)

    for cpath, reader, af, pid, _ in container_entries:
        if cpath.lower().endswith(".wzjson"):
            wzjs_entries.append((cpath, reader, af, pid))
            if af is not None and pid is not None:
                handled_keys.add((id(af), pid))
            by_prefix[_folder_prefix(cpath, 3)].append((cpath, reader, af, pid))

    # 兜底：若 container 中没有 .wzjson，快速抽检前 20 个 MonoBehaviour 看看是否裸含 WZJS 魔数
    if not wzjs_entries and mb_objs:
        for obj in mb_objs[:20]:
            try:
                raw = safe_get_raw_data(obj)
                end = bundle_io.mono_header_end(raw)
                payload = raw[end:] if end else raw
                if bundle_io.is_wzjs_payload(payload) or bundle_io.is_wzjs_payload(raw):
                    af = getattr(obj, "assets_file", None)
                    pid = getattr(obj, "path_id", None)
                    cpaths = container_map.get((id(af), pid)) if (af is not None and pid is not None) else None
                    cpath = cpaths[0] if cpaths else f"<MonoBehaviour #{pid}>"
                    wzjs_entries.append((cpath, obj, af, pid))
                    if af is not None and pid is not None:
                        handled_keys.add((id(af), pid))
                    by_prefix[_folder_prefix(cpath, 3)].append((cpath, obj, af, pid))
            except Exception:
                continue

    if not wzjs_entries:
        return (
            {
                "total_count": 0,
                "prefix_counts": {},
                "string_or_local_paths": [],
                "samples": [],
            },
            handled_keys,
        )

    prefix_counts = {k: len(v) for k, v in sorted(by_prefix.items(), key=lambda kv: (-len(kv[1]), kv[0]))}

    # 专门列出 string / local 相关路径清单（便于定位地图名/怪物名/NPC名总表）
    string_paths: List[str] = []
    for cpath, _, _, _ in wzjs_entries:
        low = cpath.lower()
        if any(k in low for k in ("string", "local", "mapname", "mobname", "npcname")):
            string_paths.append(cpath)
            if len(string_paths) >= 60:
                break

    # 选择高价值多样化样本
    sorted_prefixes = sorted(by_prefix.keys(), key=lambda p: _path_priority_score(p))
    selected: List[Tuple[str, Any, Any, Optional[int]]] = []
    selected_paths: Set[str] = set()

    for pref in sorted_prefixes:
        if len(selected) >= MAX_WZJS_SAMPLES_PER_BUNDLE:
            break
        group = by_prefix[pref]
        low_pref = pref.lower()

        if "string" in low_pref or "local" in low_pref:
            # 字符串目录：优先挑文件名含 map / mob / npc 的总表
            prio_group = sorted(
                group,
                key=lambda item: (
                    0 if any(k in item[0].lower() for k in ("map", "mob", "npc")) else 1,
                    item[0].lower(),
                ),
            )
            quota = min(4, MAX_WZJS_SAMPLES_PER_BUNDLE - len(selected))
            for item in prio_group[:quota]:
                if item[0] not in selected_paths:
                    selected.append(item)
                    selected_paths.add(item[0])
        elif "map" in low_pref or "field" in low_pref:
            # 地图目录：扫描前 40 个候选的原始字节大小，挑 1 个常规 + 1~2 个较大的完整地图
            sized: List[Tuple[int, Tuple[str, Any, Any, Optional[int]]]] = []
            for item in group[:40]:
                sz = int(getattr(item[1], "byte_size", 0) or 0)
                if sz <= 0:
                    try:
                        sz = len(safe_get_raw_data(item[1]))
                    except Exception:
                        sz = 0
                sized.append((sz, item))
            sized.sort(key=lambda pair: pair[0], reverse=True)
            picks = [pair[1] for pair in sized[:2]]
            if len(sized) >= 4:
                picks.append(sized[len(sized) // 2][1])
            quota = min(3, MAX_WZJS_SAMPLES_PER_BUNDLE - len(selected))
            for item in picks[:quota]:
                if item[0] not in selected_paths:
                    selected.append(item)
                    selected_paths.add(item[0])
        else:
            quota = min(1, MAX_WZJS_SAMPLES_PER_BUNDLE - len(selected))
            for item in group[:quota]:
                if item[0] not in selected_paths:
                    selected.append(item)
                    selected_paths.add(item[0])

    samples: List[Dict[str, Any]] = []
    for cpath, reader, _, pid in selected:
        entry: Dict[str, Any] = {
            "container_path": cpath,
            "path_id": pid,
        }
        try:
            raw = safe_get_raw_data(reader)
            entry["raw_size"] = len(raw)
            decoded, ver = bundle_io.decode_wzjs_from_raw(raw)
            if decoded is None:
                entry["status"] = "NOT_WZJS"
                entry["raw_head_hex"] = raw[:48].hex()
            else:
                entry["status"] = "DECODED_OK"
                entry["wzjs_version"] = ver
                if isinstance(decoded, dict):
                    entry["top_level_keys"] = list(decoded.keys())[:60]
                entry["structure"] = summarize_structure(decoded)
        except Exception as exc:
            entry["status"] = "DECODE_ERROR"
            entry["error"] = f"{type(exc).__name__}: {exc}"
        samples.append(entry)

    return (
        {
            "total_count": len(wzjs_entries),
            "prefix_counts": prefix_counts,
            "string_or_local_paths": string_paths,
            "samples": samples,
        },
        handled_keys,
    )


def probe_spritesheets(
    container_entries: List[Tuple[str, Any, Any, Optional[int], str]],
) -> Tuple[Dict[str, Any], Set[Tuple[int, int]]]:
    """探测 Unity Classic SpriteSheet `.wzspritesheet` / `.asset` 条目及疑似小地图子图。"""
    sheet_entries: List[Tuple[str, Any, Any, Optional[int]]] = []
    handled_keys: Set[Tuple[int, int]] = set()
    page_png_paths: List[str] = []

    for cpath, reader, af, pid, tname in container_entries:
        low = cpath.lower()
        if low.endswith(".png") and re.search(r"_\d+\.png$", low):
            if len(page_png_paths) < 30:
                page_png_paths.append(cpath)
        if tname == "MonoBehaviour" and (
            "/spritesheet/" in low or low.endswith(".wzspritesheet") or low.endswith(".asset")
        ):
            sheet_entries.append((cpath, reader, af, pid))
            if af is not None and pid is not None:
                handled_keys.add((id(af), pid))

    if not sheet_entries:
        return (
            {
                "total_count": 0,
                "sample_page_pngs": page_png_paths[:10],
                "samples": [],
            },
            handled_keys,
        )

    prioritized = sorted(sheet_entries, key=lambda item: _path_priority_score(item[0]))
    samples: List[Dict[str, Any]] = []
    for cpath, reader, _, pid in prioritized[:MAX_SPRITESHEET_SAMPLES_PER_BUNDLE]:
        info: Dict[str, Any] = {"container_path": cpath, "path_id": pid}
        try:
            raw = safe_get_raw_data(reader)
            rects = bundle_io.parse_unity_spritesheet_asset(raw)
            info["raw_size"] = len(raw)
            info["entry_count"] = len(rects)
            items = list(rects.items())
            info["sample_entries"] = {k: list(v) for k, v in items[:10]}
            mm_hits = {
                k: list(v)
                for k, v in items
                if any(h in k.lower() for h in ("minimap", "canvas", "map"))
            }
            if mm_hits:
                info["minimap_or_map_hits_count"] = len(mm_hits)
                info["minimap_or_map_hits_sample"] = dict(list(mm_hits.items())[:15])
        except Exception as exc:
            info["error"] = f"{type(exc).__name__}: {exc}"
        samples.append(info)

    return (
        {
            "total_count": len(sheet_entries),
            "sample_paths": [x[0] for x in prioritized[:30]],
            "sample_page_pngs": page_png_paths[:15],
            "samples": samples,
        },
        handled_keys,
    )


def probe_single_bundle(
    UnityPy: Any,
    file_path: Path,
    typetree_db: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """探测单个 .bundle 文件并返回结构化结果（自动支持 AddressableShield 与惰性读取）。"""
    file_size = file_path.stat().st_size
    result: Dict[str, Any] = {
        "file": str(file_path),
        "file_size": file_size,
        "status": "OK",
        "is_shield_envelope": False,
    }

    env: Any = None
    try:
        env = bundle_io.open_bundle_lazy(UnityPy, file_path, include_resources=False)
        result["is_shield_envelope"] = bool(getattr(env, "_is_shield", False))
        all_objects = list(env.objects)
        env_files_summary = {
            str(k): type(v).__name__ for k, v in (getattr(env, "files", None) or {}).items()
        }

        # 如果标准加载结果为空（0 对象），自动检查文件头并试探偏移/单字节 XOR
        if not all_objects:
            diag = diagnose_raw_file_header(file_path)
            result["header_diagnosis"] = diag
            result["env_files"] = env_files_summary

            offset = diag.get("unityfs_offset")
            if isinstance(offset, int) and offset > 0:
                try:
                    sliced = file_path.read_bytes()[offset:]
                    env2 = UnityPy.load(BytesIO(sliced))
                    objs2 = list(env2.objects)
                    if objs2:
                        bundle_io.close_bundle_env(env)
                        env = env2
                        all_objects = objs2
                        result["detected_header_offset"] = offset
                except Exception as exc:
                    result["offset_retry_error"] = f"{type(exc).__name__}: {exc}"

            xor_key = diag.get("suspected_single_byte_xor")
            if not all_objects and isinstance(xor_key, int) and file_size <= 64 * 1024 * 1024:
                try:
                    raw_all = file_path.read_bytes()
                    xored = bytes(b ^ xor_key for b in raw_all)
                    env2 = UnityPy.load(BytesIO(xored))
                    objs2 = list(env2.objects)
                    if objs2:
                        bundle_io.close_bundle_env(env)
                        env = env2
                        all_objects = objs2
                        result["detected_single_byte_xor"] = f"0x{xor_key:02x}"
                except Exception as exc:
                    result["xor_retry_error"] = f"{type(exc).__name__}: {exc}"

            if not all_objects:
                result["status"] = "EMPTY_OR_UNRECOGNIZED"
                result["total_objects"] = 0
                return result

        # 收集内部 SerializedFile 元信息（Unity 版本、外部依赖、enable_type_tree）
        sf_map: Dict[int, Any] = {}
        for obj in all_objects:
            af = getattr(obj, "assets_file", None)
            if af is not None and id(af) not in sf_map:
                sf_map[id(af)] = af

        unity_versions: List[str] = []
        serialized_files_info: List[Dict[str, Any]] = []
        for sf in sf_map.values():
            u_ver = getattr(sf, "unity_version", None) or ""
            if u_ver and u_ver not in unity_versions:
                unity_versions.append(u_ver)
            header = getattr(sf, "header", None)
            enable_tt = getattr(sf, "enable_type_tree", None)
            if enable_tt is None and header is not None:
                enable_tt = getattr(header, "enable_type_tree", None)
            serialized_files_info.append(
                {
                    "name": getattr(sf, "name", ""),
                    "unity_version": u_ver,
                    "enable_type_tree": enable_tt,
                    "externals": get_serialized_file_externals(sf),
                }
            )

        result["unity_versions"] = unity_versions
        result["serialized_files"] = serialized_files_info

        # 若用户配置了 GAME_ROOT_DIR / MANAGED_DLL_DIR，则挂载 TypeTreeGenerator
        has_gen, gen_err = attach_typetree_generator(
            UnityPy,
            env,
            unity_versions[0] if unity_versions else None,
            GAME_ROOT_DIR,
            MANAGED_DLL_DIR,
        )
        if gen_err:
            result["typetree_generator_warning"] = gen_err

        # 构建 Container 路径映射、扩展名统计与目录前缀汇总
        (
            container_map,
            container_samples,
            ext_counts,
            prefix2_counts,
            prefix3_counts,
            container_entries,
        ) = build_container_maps(env)
        result["container_count"] = len(container_entries)
        result["container_ext_counts"] = ext_counts
        result["container_prefix2_counts"] = prefix2_counts
        result["container_prefix3_counts"] = prefix3_counts
        result["container_samples"] = container_samples

        type_counts: Counter = Counter()
        by_type: Dict[str, List[Any]] = defaultdict(list)
        obj_index: Dict[Tuple[int, int], Dict[str, Any]] = {}
        eager_peek = len(all_objects) <= 2000

        for obj in all_objects:
            tname = getattr(getattr(obj, "type", None), "name", str(getattr(obj, "type", "Unknown")))
            type_counts[tname] += 1
            by_type[tname].append(obj)
            af = getattr(obj, "assets_file", None)
            pid = getattr(obj, "path_id", 0)
            if af is not None:
                cpaths = container_map.get((id(af), pid))
                fallback_name = Path(cpaths[0]).name if cpaths else None
                obj_index[(id(af), pid)] = {
                    "type": tname,
                    "name": safe_peek_name(obj) if eager_peek else fallback_name,
                }

        result["total_objects"] = len(all_objects)
        result["type_counts"] = dict(type_counts.most_common())

        # 0. WZJS (.wzjson) 与 SpriteSheet 优先探测
        mb_objs = by_type.get("MonoBehaviour", [])
        wzjs_report, wzjs_keys = probe_wzjs_assets(container_entries, mb_objs, container_map)
        sheet_report, sheet_keys = probe_spritesheets(container_entries)
        result["wzjs_assets"] = wzjs_report
        result["spritesheets"] = sheet_report
        specialized_mb_keys = wzjs_keys | sheet_keys

        # 1. MonoScript 列表
        monoscripts: List[Dict[str, Any]] = []
        for obj in by_type.get("MonoScript", [])[:100]:
            try:
                sd = safe_parse_dict(obj)
                monoscripts.append(
                    {
                        "path_id": getattr(obj, "path_id", None),
                        "m_Name": sd.get("m_Name", ""),
                        "m_AssemblyName": sd.get("m_AssemblyName", ""),
                        "m_Namespace": sd.get("m_Namespace", ""),
                        "m_ClassName": sd.get("m_ClassName", ""),
                    }
                )
            except Exception as exc:
                monoscripts.append(
                    {"path_id": getattr(obj, "path_id", None), "error": f"{type(exc).__name__}: {exc}"}
                )
        if monoscripts:
            result["monoscripts"] = monoscripts

        # 2. 其余普通 MonoBehaviour 探测（排除已由 WZJS / SpriteSheet 解析的条目）
        other_mb_objs = [
            obj
            for obj in mb_objs
            if (id(getattr(obj, "assets_file", None)), getattr(obj, "path_id", 0)) not in specialized_mb_keys
        ]
        mb_status_counts: Counter = Counter()
        mb_script_counts: Counter = Counter()
        mb_missing_scripts: Counter = Counter()
        mb_samples: List[Dict[str, Any]] = []
        mb_samples_per_sig: Counter = Counter()
        sig_missing_tt: Set[str] = set()
        mb_errors: List[str] = []

        if wzjs_keys:
            mb_status_counts["HANDLED_AS_WZJS"] = len(wzjs_keys)
        if sheet_keys:
            mb_status_counts["HANDLED_AS_SPRITESHEET"] = len(sheet_keys)

        max_samples_per_sig = max(1, min(2, MAX_SAMPLES_PER_TYPE))
        max_total_mb_samples = max(MAX_SAMPLES_PER_TYPE, 12)
        mb_scan_limit = 300

        for idx, obj in enumerate(other_mb_objs):
            af = getattr(obj, "assets_file", None)
            cpaths = container_map.get((id(af), getattr(obj, "path_id", 0))) if af is not None else None
            cpath = cpaths[0] if cpaths else None

            if idx >= mb_scan_limit:
                emb, _ = has_embedded_typetree(obj)
                mb_status_counts["HAS_TYPETREE_UNSCANNED" if (emb or has_gen) else "NO_TYPETREE_UNSCANNED"] += 1
                continue

            try:
                sig = "UnknownScript"
                try:
                    base_inst = safe_parse_object(obj, check_read=False)
                    sp = getattr(base_inst, "m_Script", None)
                    if sp is not None:
                        s_fid, s_pid = get_pptr_ids(sp)
                        s_reader = deref_pptr(sp, af)
                        if s_reader is not None:
                            sd = safe_parse_dict(s_reader)
                            s_asm = str(sd.get("m_AssemblyName", "") or "")
                            s_ns = str(sd.get("m_Namespace", "") or "")
                            s_cls = str(sd.get("m_ClassName", "") or "")
                            if s_cls:
                                sig = f"{s_asm}::{s_ns}.{s_cls}" if s_ns else f"{s_asm}::{s_cls}"
                        if sig == "UnknownScript":
                            sig = describe_pptr_ref(s_fid, s_pid, af, obj_index) or f"Script({s_fid},{s_pid})"
                except Exception:
                    sig = f"Name:{safe_peek_name(obj) or 'Unknown'}"

                mb_script_counts[sig] += 1
                need_expand = (
                    len(mb_samples) < max_total_mb_samples
                    and mb_samples_per_sig[sig] < max_samples_per_sig
                )

                if need_expand:
                    mb_info = inspect_monobehaviour(obj, cpath, obj_index, typetree_db, has_gen)
                    mb_status_counts[mb_info["status"]] += 1
                    mb_samples_per_sig[sig] += 1
                    if mb_info["status"] == "NO_TYPETREE_RAW_ONLY":
                        sig_missing_tt.add(sig)
                        mb_missing_scripts[sig] += 1
                    mb_samples.append(mb_info)
                else:
                    emb, _ = has_embedded_typetree(obj)
                    if sig in sig_missing_tt or (not emb and not has_gen):
                        mb_status_counts["NO_TYPETREE_RAW_ONLY"] += 1
                        mb_missing_scripts[sig] += 1
                    else:
                        mb_status_counts["HAS_TYPETREE_NOT_EXPANDED"] += 1
            except Exception as exc:
                mb_errors.append(f"path_id={getattr(obj, 'path_id', None)}: {type(exc).__name__}: {exc}")

        result["monobehaviours"] = {
            "total_count": len(mb_objs),
            "non_specialized_count": len(other_mb_objs),
            "scanned_count": min(len(other_mb_objs), mb_scan_limit),
            "status_counts": dict(mb_status_counts),
            "script_class_counts": dict(mb_script_counts.most_common(40)),
            "missing_typetree_scripts": dict(mb_missing_scripts.most_common(40)),
            "samples": mb_samples,
            "errors": mb_errors[:10],
        }

        # 3. TextAsset 探测
        ta_objs = by_type.get("TextAsset", [])
        ta_samples: List[Dict[str, Any]] = []
        ta_all_names: List[str] = []
        for idx, obj in enumerate(ta_objs):
            af = getattr(obj, "assets_file", None)
            cpaths = container_map.get((id(af), getattr(obj, "path_id", 0))) if af is not None else None
            cpath = cpaths[0] if cpaths else None
            if idx < 40:
                pname = safe_peek_name(obj) or (Path(cpath).name if cpath else None)
                if pname:
                    ta_all_names.append(pname)
            if idx < MAX_SAMPLES_PER_TYPE:
                try:
                    ta_samples.append(inspect_text_asset(obj, cpath))
                except Exception as exc:
                    ta_samples.append(
                        {
                            "path_id": getattr(obj, "path_id", None),
                            "m_Name": (Path(cpath).name if cpath else ""),
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    )
        result["text_assets"] = {
            "total_count": len(ta_objs),
            "sample_names": ta_all_names[:30],
            "samples": ta_samples,
        }

        # 4. Texture2D 探测（常规前 N 个 + 优先包含疑似小地图贴图）
        tex_objs = by_type.get("Texture2D", [])
        tex_samples: List[Dict[str, Any]] = []
        tex_minimap_hits: List[Dict[str, Any]] = []
        for idx, obj in enumerate(tex_objs):
            af = getattr(obj, "assets_file", None)
            cpaths = container_map.get((id(af), getattr(obj, "path_id", 0))) if af is not None else None
            cpath = cpaths[0] if cpaths else None
            hint_str = cpath or (safe_peek_name(obj) if (idx < 200 or eager_peek) else "") or ""
            is_mm = any(h in hint_str.lower() for h in MINIMAP_HINTS)
            if idx < MAX_SAMPLES_PER_TYPE or (is_mm and len(tex_minimap_hits) < 10):
                try:
                    t_info = inspect_texture2d(obj, cpath)
                    if idx < MAX_SAMPLES_PER_TYPE:
                        tex_samples.append(t_info)
                    if t_info["is_minimap_candidate"] and len(tex_minimap_hits) < 10:
                        tex_minimap_hits.append(t_info)
                except Exception as exc:
                    if idx < MAX_SAMPLES_PER_TYPE:
                        tex_samples.append(
                            {"path_id": getattr(obj, "path_id", None), "error": f"{type(exc).__name__}: {exc}"}
                        )
        result["textures_2d"] = {
            "total_count": len(tex_objs),
            "samples": tex_samples,
            "minimap_candidates": tex_minimap_hits,
        }

        # 5. Sprite 探测（常规前 N 个 + 疑似小地图 Sprite）
        sp_objs = by_type.get("Sprite", [])
        sp_samples: List[Dict[str, Any]] = []
        sp_minimap_hits: List[Dict[str, Any]] = []
        for idx, obj in enumerate(sp_objs):
            af = getattr(obj, "assets_file", None)
            cpaths = container_map.get((id(af), getattr(obj, "path_id", 0))) if af is not None else None
            cpath = cpaths[0] if cpaths else None
            hint_str = cpath or (safe_peek_name(obj) if (idx < 200 or eager_peek) else "") or ""
            is_mm = any(h in hint_str.lower() for h in MINIMAP_HINTS)
            if idx < MAX_SAMPLES_PER_TYPE or (is_mm and len(sp_minimap_hits) < 10):
                try:
                    s_info = inspect_sprite(obj, cpath, obj_index)
                    if idx < MAX_SAMPLES_PER_TYPE:
                        sp_samples.append(s_info)
                    if s_info["is_minimap_candidate"] and len(sp_minimap_hits) < 10:
                        sp_minimap_hits.append(s_info)
                except Exception as exc:
                    if idx < MAX_SAMPLES_PER_TYPE:
                        sp_samples.append(
                            {"path_id": getattr(obj, "path_id", None), "error": f"{type(exc).__name__}: {exc}"}
                        )
        result["sprites"] = {
            "total_count": len(sp_objs),
            "samples": sp_samples,
            "minimap_candidates": sp_minimap_hits,
        }

        # 6. GameObject & 层级探测
        go_objs = by_type.get("GameObject", [])
        tf_objs = by_type.get("Transform", []) + by_type.get("RectTransform", [])
        if go_objs:
            result["game_objects"] = inspect_gameobject_hierarchy(
                go_objs, tf_objs, obj_index, container_map, MAX_SAMPLES_PER_TYPE
            )
        else:
            result["game_objects"] = {"total_count": 0, "samples": [], "root_hierarchy_preview": []}

        # 7. 其他资源类型示例名
        covered = {"MonoBehaviour", "TextAsset", "Texture2D", "Sprite", "GameObject", "MonoScript"}
        other_samples: Dict[str, List[str]] = {}
        for tname, objs in by_type.items():
            if tname in covered:
                continue
            names = [n for n in (safe_peek_name(o) for o in objs[:8]) if n]
            if names:
                other_samples[tname] = names[:5]
        if other_samples:
            result["other_type_sample_names"] = other_samples

    except Exception as exc:
        result["status"] = "ERROR"
        result["error"] = f"{type(exc).__name__}: {exc}"
        try:
            result["header_diagnosis"] = diagnose_raw_file_header(file_path)
        except Exception as diag_exc:
            result["header_diagnosis_error"] = f"{type(diag_exc).__name__}: {diag_exc}"
    finally:
        bundle_io.close_bundle_env(env)

    return result


# ------------------------------ 文件收集与控制台输出 ------------------------------


def collect_target_files(
    target_path: Path,
    extensions: Optional[Sequence[str]],
    recursive: bool,
) -> Tuple[List[Path], Counter]:
    """收集待探测文件列表；若目录内未匹配到后缀，附带实际后缀统计方便排查。"""
    if target_path.is_file():
        return ([target_path], Counter([target_path.suffix.lower()]))
    if not target_path.is_dir():
        raise FileNotFoundError(f"目标路径不存在: {target_path}")

    ext_set = {e.lower() for e in extensions} if extensions else None
    matched: List[Path] = []
    seen_exts: Counter = Counter()

    iterator: Iterable[Path] = target_path.rglob("*") if recursive else target_path.glob("*")
    for p in sorted(iterator):
        if not p.is_file():
            continue
        suf = p.suffix.lower() or "<无后缀>"
        seen_exts[suf] += 1
        if ext_set is None or p.suffix.lower() in ext_set:
            matched.append(p)
    return (matched, seen_exts)


def print_bundle_summary(res: Dict[str, Any]) -> None:
    """以清晰可读的方式打印单个 bundle 的探测结果。"""
    sep = "=" * 84
    print(f"\n{sep}")
    print(f"[FILE] {res['file']}  ({res['file_size']:,} bytes)")

    if res["status"] != "OK":
        if res["status"] == "EMPTY_OR_UNRECOGNIZED":
            print("[WARN] UnityPy 未从该文件解析出任何对象 (0 objects)，已自动检查原始文件头：")
        else:
            print(f"[ERROR] 加载/解析失败: {res.get('error')}")
        if res.get("env_files"):
            print(f"  - env.files   : {res['env_files']}")
        diag = res.get("header_diagnosis")
        if diag:
            print(f"  - 文件头 Hex  : {diag.get('head_64_hex')}")
            print(f"  - 文件头 ASCII: {diag.get('head_64_ascii')}")
            if diag.get("xor_vs_unityfs_hex"):
                print(
                    f"  - ^UnityFS\\0 : hex={diag['xor_vs_unityfs_hex']}  ascii={diag.get('xor_vs_unityfs_ascii')!r}"
                )
            if diag.get("tail_32_hex"):
                print(f"  - 文件尾 Hex  : {diag['tail_32_hex']}")
            print(f"  - 诊断提示    : {diag.get('hint')}")
        if res.get("offset_retry_error"):
            print(f"  - 偏移重试错误: {res['offset_retry_error']}")
        if res.get("xor_retry_error"):
            print(f"  - XOR重试错误 : {res['xor_retry_error']}")
        return

    if "detected_header_offset" in res:
        print(f"[INFO] 检测到自定义文件头偏移 {res['detected_header_offset']} 字节，跳过前缀后解析成功！")
    if "detected_single_byte_xor" in res:
        print(f"[INFO] 检测到单字节 XOR ({res['detected_single_byte_xor']})，内存试探解密后解析成功！")

    shield_tag = " | AddressableShield=是 (0x29EFACA4)" if res.get("is_shield_envelope") else ""
    print(
        f"Unity 版本: {res.get('unity_versions') or ['未知']} | 总对象数: {res['total_objects']} | "
        f"Container 路径数: {res['container_count']}{shield_tag}"
    )
    for sf in res.get("serialized_files", []):
        print(
            f"  SerializedFile: {sf['name']} | version={sf['unity_version']} | "
            f"enable_type_tree={sf['enable_type_tree']} | externals={sf['externals']}"
        )
    if res.get("typetree_generator_warning"):
        print(f"  [WARN] {res['typetree_generator_warning']}")

    # 资源类型统计
    print("\n--- 资源类型统计 ---")
    for tname, cnt in res["type_counts"].items():
        print(f"  {tname:<24s}: {cnt}")

    # Container 路径后缀与目录前缀统计
    if res.get("container_ext_counts"):
        print(f"\n--- Container 后缀统计: {res['container_ext_counts']} ---")
    if res.get("container_prefix3_counts"):
        print("--- Container 目录前缀分布 (Top 20) ---")
        for pref, cnt in list(res["container_prefix3_counts"].items())[:20]:
            print(f"  {pref:<40s}: {cnt}")

    # Container 路径示例
    if res["container_samples"]:
        print(f"\n--- Container 路径示例 (前 {len(res['container_samples'])} / 共 {res['container_count']}) ---")
        for item in res["container_samples"]:
            print(f"  [{item['type']}] {item['path']}  (path_id={item['path_id']})")

    # WZJS (.wzjson) 探测结果
    wz = res.get("wzjs_assets") or {}
    if wz.get("total_count", 0) > 0:
        print(f"\n--- WZJS (.wzjson) 资源 (共 {wz['total_count']} 条) ---")
        if wz.get("string_or_local_paths"):
            print(f"  [字符串/本地化相关路径 (前 {min(20, len(wz['string_or_local_paths']))} / {len(wz['string_or_local_paths'])})]:")
            for spath in wz["string_or_local_paths"][:20]:
                print(f"    - {spath}")
        for i, sample in enumerate(wz.get("samples", []), 1):
            print(
                f"  [WZJS #{i}] {sample['container_path']} | status={sample.get('status')} | "
                f"ver={sample.get('wzjs_version')} | raw_size={sample.get('raw_size')}"
            )
            if sample.get("top_level_keys"):
                print(f"      top_level_keys: {sample['top_level_keys']}")
            if sample.get("error"):
                print(f"      [ERROR] {sample['error']}")
            elif "structure" in sample:
                pretty = json.dumps(sample["structure"], ensure_ascii=False, indent=2)
                for line in pretty.splitlines()[:60]:
                    print(f"      {line}")
                total_lines = len(pretty.splitlines())
                if total_lines > 60:
                    print(f"      ... (共 {total_lines} 行，完整内容见 {REPORT_OUTPUT_PATH})")

    # SpriteSheet 探测结果
    ss = res.get("spritesheets") or {}
    if ss.get("total_count", 0) > 0:
        print(f"\n--- SpriteSheet 资源 (共 {ss['total_count']} 个) ---")
        if ss.get("sample_page_pngs"):
            print(f"  配套贴图页示例: {ss['sample_page_pngs'][:6]}")
        for i, sample in enumerate(ss.get("samples", []), 1):
            if "error" in sample:
                print(f"  [SHEET #{i}] {sample['container_path']} [ERROR] {sample['error']}")
            else:
                print(
                    f"  [SHEET #{i}] {sample['container_path']} | entries={sample.get('entry_count')} | "
                    f"minimap_or_map_hits={sample.get('minimap_or_map_hits_count', 0)}"
                )
                for k, v in list((sample.get("sample_entries") or {}).items())[:5]:
                    print(f"      {k}: {v}")
                if sample.get("minimap_or_map_hits_sample"):
                    print("      [疑似小地图/地图子图命中]:")
                    for k, v in list(sample["minimap_or_map_hits_sample"].items())[:6]:
                        print(f"        {k}: {v}")

    # MonoScript
    if res.get("monoscripts"):
        print(f"\n--- 内含 MonoScript ({len(res['monoscripts'])}) ---")
        for ms in res["monoscripts"][:20]:
            if "error" in ms:
                print(f"  [ERROR] path_id={ms['path_id']}: {ms['error']}")
            else:
                print(f"  {ms['m_AssemblyName']} :: {ms['m_Namespace']}.{ms['m_ClassName']} (m_Name={ms['m_Name']})")

    # MonoBehaviour
    mb = res["monobehaviours"]
    if mb["total_count"] > 0:
        print(f"\n--- MonoBehaviour (共 {mb['total_count']} | 状态统计: {mb['status_counts']}) ---")
        if mb.get("script_class_counts"):
            print("  [脚本类分布]:")
            for sc_name, sc_cnt in list(mb["script_class_counts"].items())[:25]:
                print(f"    {sc_name}: {sc_cnt}")
        for i, sample in enumerate(mb["samples"], 1):
            sc = sample.get("script") or {}
            sc_label = (
                f"{sc.get('m_AssemblyName', '')}::{sc.get('m_Namespace', '')}.{sc.get('m_ClassName', '')}"
                if sc.get("m_ClassName")
                else (sc.get("ref") or "None")
            )
            print(
                f"  [MB #{i}] m_Name={sample.get('m_Name')!r} | path_id={sample.get('path_id')} | "
                f"status={sample.get('status')} | embedded_tt={sample.get('has_embedded_typetree')} | "
                f"raw_size={sample.get('raw_size')} | script={sc_label}"
            )
            if sample.get("container_path"):
                print(f"      container: {sample['container_path']}")
            if sample.get("status") == "NO_TYPETREE_RAW_ONLY":
                print(f"      [!] 无法读取 TypeTree: {sample.get('reason')}")
                print(f"      [!] raw_head_hex : {sample.get('raw_head_hex')}")
                if sample.get("raw_ascii_hints"):
                    print(f"      [!] ascii_hints  : {sample['raw_ascii_hints'][:8]}")
            elif "structure" in sample:
                print(f"      custom_keys ({len(sample.get('custom_keys', []))}): {sample.get('custom_keys')}")
                pretty = json.dumps(sample["structure"], ensure_ascii=False, indent=2)
                for line in pretty.splitlines()[:80]:
                    print(f"      {line}")
                total_lines = len(pretty.splitlines())
                if total_lines > 80:
                    print(f"      ... (共 {total_lines} 行，完整内容见 {REPORT_OUTPUT_PATH})")

    # TextAsset
    ta = res["text_assets"]
    if ta["total_count"] > 0:
        print(f"\n--- TextAsset (共 {ta['total_count']}) ---")
        for i, sample in enumerate(ta["samples"], 1):
            print(
                f"  [TA #{i}] m_Name={sample.get('m_Name')!r} | size={sample.get('byte_size')} | "
                f"format={sample.get('detected_format')} | container={sample.get('container_path')}"
            )
            if "error" in sample:
                print(f"      [ERROR] {sample['error']}")
            elif "structure" in sample:
                pretty = json.dumps(sample["structure"], ensure_ascii=False, indent=2)
                for line in pretty.splitlines()[:80]:
                    print(f"      {line}")
                total_lines = len(pretty.splitlines())
                if total_lines > 80:
                    print(f"      ... (共 {total_lines} 行，完整内容见 {REPORT_OUTPUT_PATH})")
            elif "preview_lines" in sample:
                if sample.get("xml_root_tag"):
                    print(
                        f"      XML root=<{sample['xml_root_tag']}> attrib={sample.get('xml_root_attrib')} "
                        f"child_tags={sample.get('xml_child_tags')}"
                    )
                for line in sample["preview_lines"][:15]:
                    print(f"      | {line[:160]}")
            else:
                print(f"      head_hex={sample.get('head_hex')} | ascii_hints={sample.get('ascii_hints', [])[:8]}")

    # Texture2D
    tex = res["textures_2d"]
    if tex["total_count"] > 0:
        print(f"\n--- Texture2D (共 {tex['total_count']}) ---")
        for t in tex["samples"]:
            if "error" in t:
                print(f"  [ERROR] path_id={t['path_id']}: {t['error']}")
            else:
                tag = " [疑似小地图]" if t.get("is_minimap_candidate") else ""
                print(
                    f"  m_Name={t['m_Name']!r} | {t['width']}x{t['height']} | fmt={t['texture_format']} | "
                    f"container={t['container_path']}{tag}"
                )
        extra_mm = [t for t in tex["minimap_candidates"] if t not in tex["samples"]]
        if extra_mm:
            print("  [疑似小地图额外命中]:")
            for t in extra_mm:
                print(
                    f"    m_Name={t['m_Name']!r} | {t['width']}x{t['height']} | container={t['container_path']}"
                )

    # Sprite
    sp = res["sprites"]
    if sp["total_count"] > 0:
        print(f"\n--- Sprite (共 {sp['total_count']}) ---")
        for s in sp["samples"]:
            if "error" in s:
                print(f"  [ERROR] path_id={s['path_id']}: {s['error']}")
            else:
                tag = " [疑似小地图]" if s.get("is_minimap_candidate") else ""
                print(
                    f"  m_Name={s['m_Name']!r} | rect={s['rect']} | ppu={s['pixels_to_units']} | "
                    f"tex={s['texture']} | container={s['container_path']}{tag}"
                )
        extra_mm = [s for s in sp["minimap_candidates"] if s not in sp["samples"]]
        if extra_mm:
            print("  [疑似小地图额外命中]:")
            for s in extra_mm:
                print(f"    m_Name={s['m_Name']!r} | rect={s['rect']} | container={s['container_path']}")

    # GameObject
    go = res["game_objects"]
    if go["total_count"] > 0:
        print(f"\n--- GameObject (共 {go['total_count']}) ---")
        for g in go["samples"]:
            if "error" in g:
                print(f"  [ERROR] path_id={g['path_id']}: {g['error']}")
            else:
                print(f"  m_Name={g['m_Name']!r} | active={g['is_active']} | components={g['components']}")
        if go["root_hierarchy_preview"]:
            print("  [根节点层级预览 (最多 3 层)]:")
            pretty_tree = json.dumps(go["root_hierarchy_preview"][:5], ensure_ascii=False, indent=2)
            for line in pretty_tree.splitlines()[:60]:
                print(f"    {line}")


def print_global_summary(results: List[Dict[str, Any]]) -> None:
    """打印跨所有扫描文件的汇总统计与 MonoBehaviour TypeTree 缺失提醒。"""
    global_types: Counter = Counter()
    ok_files = 0
    err_files = 0
    total_mb = 0
    missing_tt_mb = 0
    missing_scripts: Counter = Counter()
    all_unity_versions = set()
    all_externals = set()

    for res in results:
        if res["status"] != "OK":
            err_files += 1
            continue
        ok_files += 1
        global_types.update(res.get("type_counts", {}))
        all_unity_versions.update(res.get("unity_versions", []))
        for sf in res.get("serialized_files", []):
            all_externals.update(sf.get("externals", []))
        mb = res.get("monobehaviours", {})
        total_mb += mb.get("total_count", 0)
        sc = mb.get("status_counts", {})
        missing_tt_mb += sc.get("NO_TYPETREE_RAW_ONLY", 0) + sc.get("NO_TYPETREE_UNSCANNED", 0)
        missing_scripts.update(mb.get("missing_typetree_scripts", {}))

    print("\n" + "#" * 84)
    print(f"[全局探测汇总] 成功: {ok_files} 个文件 | 失败/跳过: {err_files} 个文件")
    print(f"识别到的 Unity 版本: {sorted(all_unity_versions) or ['未知']}")
    print("全局资源类型统计:")
    for tname, cnt in global_types.most_common():
        print(f"  {tname:<24s}: {cnt}")

    if missing_tt_mb > 0:
        print("\n" + "!" * 84)
        print(f"⚠️  检测到 {missing_tt_mb}/{total_mb} 个 MonoBehaviour 缺少 TypeTree（仅拿到 raw_data）！")
        if missing_scripts:
            print("涉及的脚本引用（样本）:")
            for sc, cnt in missing_scripts.most_common(15):
                print(f"  - {sc} (样本数: {cnt})")
        if all_externals:
            print(f"Bundle 引用的外部依赖文件: {sorted(all_externals)[:15]}")
        print(
            "\n为了安全准确地解码这些 MonoBehaviour（严禁盲猜二进制偏移），请按以下任一方案补充后重新运行本脚本：\n"
            "  方案 A（推荐，直接用游戏客户端程序集）：\n"
            "    1. 安装: pip install TypeTreeGeneratorAPI\n"
            "    2. 若是完整游戏目录（含 GameAssembly.dll + global-metadata.dat 或 *_Data/Managed）：\n"
            "       在顶部配置 GAME_ROOT_DIR = r\"游戏根目录\"（或通过 --game-root 传入）\n"
            "    3. 若已有 Managed/*.dll 或 Il2CppDumper 导出的 DummyDll 目录：\n"
            "       在顶部配置 MANAGED_DLL_DIR = r\"DLL目录\"（或通过 --dll-dir 传入）\n"
            "  方案 B（提供外部 TypeTree dump）：\n"
            "    使用 TypeTreeDumper / AssetStudio 导出 typetree.json，配置 TYPETREE_JSON_PATH（或 --typetree-json）。\n"
            "  方案 C（如果地图数据其实在 TextAsset / JSON / XML 里）：\n"
            "    若上方 TextAsset 已包含完整地图数据，则无需解码这些 MonoBehaviour，直接把本探测结果发给我即可。"
        )
        print("!" * 84)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Unity .bundle 地图结构探测脚本（第一步）")
    parser.add_argument("--path", default=TARGET_PATH, help="目标 .bundle 文件或目录路径")
    parser.add_argument("--ext", default=None, help="逗号分隔的后缀过滤，如 .bundle,.ab；传 ALL 扫描所有文件")
    parser.add_argument("--filter", default=None, help="按文件名关键字过滤（不区分大小写，如 json 或 map）")
    parser.add_argument("--no-recursive", action="store_true", help="目录模式下不递归子目录")
    parser.add_argument("--max-files", type=int, default=MAX_FILES, help="最多深度探测的文件数，0 表示不限制")
    parser.add_argument("--max-samples", type=int, default=MAX_SAMPLES_PER_TYPE, help="每种类型打印的示例条数")
    parser.add_argument("--report", default=REPORT_OUTPUT_PATH, help="完整探测报告 JSON 输出路径；传 NONE 不保存")
    parser.add_argument("--cn-key", default=UNITY_CN_KEY, help="Unity CN 解密密钥（可选）")
    parser.add_argument("--unity-version", default=FALLBACK_UNITY_VERSION, help="手动指定 Unity 回退版本（可选）")
    parser.add_argument("--disable-boost", action="store_true", default=DISABLE_TYPETREE_BOOST, help="禁用 C TypeTree 加速")
    parser.add_argument("--game-root", default=GAME_ROOT_DIR, help="游戏根目录，用于自动生成 MonoBehaviour TypeTree")
    parser.add_argument("--dll-dir", default=MANAGED_DLL_DIR, help="Managed/DummyDll 目录，用于生成 TypeTree")
    parser.add_argument("--typetree-json", default=TYPETREE_JSON_PATH, help="外部 typetree.json 路径")
    return parser.parse_args()


def main() -> int:
    global MAX_SAMPLES_PER_TYPE, REPORT_OUTPUT_PATH, FALLBACK_UNITY_VERSION
    global GAME_ROOT_DIR, MANAGED_DLL_DIR, TYPETREE_JSON_PATH

    configure_console_encoding()
    args = parse_args()

    MAX_SAMPLES_PER_TYPE = max(1, args.max_samples)
    REPORT_OUTPUT_PATH = None if (args.report is None or str(args.report).upper() == "NONE") else args.report
    FALLBACK_UNITY_VERSION = args.unity_version
    GAME_ROOT_DIR = args.game_root
    MANAGED_DLL_DIR = args.dll_dir
    TYPETREE_JSON_PATH = args.typetree_json

    extensions: Optional[Tuple[str, ...]] = TARGET_EXTENSIONS
    if args.ext is not None:
        if args.ext.strip().upper() == "ALL":
            extensions = None
        else:
            extensions = tuple(
                e if e.startswith(".") else f".{e}"
                for e in (part.strip() for part in args.ext.split(","))
                if e
            )

    max_files: Optional[int] = None if (args.max_files is not None and args.max_files <= 0) else args.max_files

    UnityPy = import_unitypy()
    print(f"[INFO] UnityPy 版本: {getattr(UnityPy, '__version__', 'unknown')}")

    if args.cn_key:
        if hasattr(UnityPy, "set_assetbundle_decrypt_key"):
            UnityPy.set_assetbundle_decrypt_key(args.cn_key)
            print("[INFO] 已启用 Unity CN AssetBundle 解密密钥")
        else:
            print("[WARN] 当前 UnityPy 版本不支持 set_assetbundle_decrypt_key，请升级 UnityPy", file=sys.stderr)

    if FALLBACK_UNITY_VERSION:
        try:
            import UnityPy.config  # type: ignore

            UnityPy.config.FALLBACK_UNITY_VERSION = FALLBACK_UNITY_VERSION
            print(f"[INFO] 已设置 FALLBACK_UNITY_VERSION = {FALLBACK_UNITY_VERSION}")
        except Exception as exc:
            print(f"[WARN] 设置 FALLBACK_UNITY_VERSION 失败: {exc}", file=sys.stderr)

    if args.disable_boost:
        try:
            from UnityPy.helpers import TypeTreeHelper  # type: ignore

            TypeTreeHelper.read_typetree_boost = False
            print("[INFO] 已关闭 TypeTree C 加速（使用纯 Python 解析）")
        except Exception as exc:
            print(f"[WARN] 关闭 TypeTree boost 失败: {exc}", file=sys.stderr)

    typetree_db = load_external_typetree_json(TYPETREE_JSON_PATH)

    target_path = Path(args.path).expanduser()
    try:
        files, seen_exts = collect_target_files(target_path, extensions, recursive=not args.no_recursive)
    except FileNotFoundError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2

    if args.filter:
        kw = args.filter.lower()
        files = [p for p in files if kw in p.name.lower()]

    if not files:
        print(f"[WARN] 在 {target_path} 下未找到匹配后缀 {extensions}（filter={args.filter!r}）的文件！")
        if seen_exts:
            print(f"[HINT] 该目录下实际存在的后缀统计: {dict(seen_exts.most_common(15))}")
            print("       可通过 --ext ALL 扫描全部文件，或修改顶部 TARGET_EXTENSIONS。")
        return 1

    total_found = len(files)
    discovered_files = [
        {
            "name": p.name,
            "rel_path": str(p.relative_to(target_path)) if target_path.is_dir() else p.name,
            "size": p.stat().st_size,
        }
        for p in files
    ]
    print(f"[INFO] 共发现 {total_found} 个目标文件：")
    for item in discovered_files[:100]:
        print(f"  - {item['rel_path']}  ({item['size']:,} bytes)")
    if total_found > 100:
        print(f"  ... (其余 {total_found - 100} 个见 {REPORT_OUTPUT_PATH})")

    if max_files is not None and total_found > max_files:
        print(f"[INFO] 本次深度探测前 {max_files} 个（传 --max-files 0 扫全部，或 --filter 关键字指定文件）。")
        files = files[:max_files]
    else:
        print("[INFO] 开始逐一探测...")

    results: List[Dict[str, Any]] = []
    for file_path in files:
        res = probe_single_bundle(UnityPy, file_path, typetree_db)
        results.append(res)
        print_bundle_summary(res)

    print_global_summary(results)

    if REPORT_OUTPUT_PATH:
        report_path = Path(REPORT_OUTPUT_PATH)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "unitypy_version": getattr(UnityPy, "__version__", "unknown"),
            "target_path": str(target_path),
            "total_files_found": total_found,
            "discovered_files": discovered_files,
            "files_probed": len(results),
            "results": results,
        }
        with report_path.open("w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        print(f"\n[DONE] 完整探测报告已保存为 UTF-8 JSON: {report_path.resolve()}")
        print("       请将控制台输出或该 JSON 报告（可截取关键片段）发回给我，我将据此编写零猜测的全量提取器。")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
