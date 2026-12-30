#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Unity `.bundle` 地图数据全量提取工具（第二步：正式全量导出）
==============================================================
基于探测确认的真实数据结构编写（零猜测、零遗漏）：
  1. 地图数据：`WzAssets/Json/Map/Map/Map*/<map_id>.wzjson`（WZJS v5/v6 节点树）
  2. 中文名称表：`WzAssets/Json/String/CN/{Map,Mob,Npc}.json`（UTF-8 JSON TextAsset）
  3. 小地图贴图：`WzAssets/SpriteSheet/CN/Map/Map/Map*/<map_id>.asset` 中的 `miniMap/canvas`
     矩形 + 配套 `<map_id>_<page>.png`（Texture2D，自动处理 Unity 左下原点 Y 轴翻转）
  4. 自动兼容普通 UnityFS 与 GUPS AddressableShield (`0x29EFACA4`) 封装，并采用惰性流读取。

导出内容（每张地图一个独立 UTF-8 JSON，`ensure_ascii=False`）：
  - 基础元数据与边界（完整保留 `info` 原始字段与类型、`VR*`/`MR*`、`link` 复用链与中文名关联）
  - 小地图参数（`width`/`height`/`centerX`/`centerY`/`mag` 等 + 可选导出小地图 PNG）
  - 平台骨架 `foothold`（保留 `layer`/`group`/`id`、`x1/y1/x2/y2`、`prev/next`、`piece`、物理属性，绝不丢弃竖直墙体）
  - 绳索与梯子 `ladderRope`（`x/y1/y2`、`l`/`kind`、`uf`、`page` 等）
  - 传送门 `portal`（`pn`/`pt`/`x`/`y`/`tm`/`tn`/`script` 及全部扩展字段）
  - 实体与刷怪点 `life`（按 `type` 区分 `mobs` / `npcs` / `other`，保留全部原始字段并关联中文名）
  - 未知字段兜底 `extra`（递归完整序列化所有其余节点/属性，严禁跳过丢弃）
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

try:
    import bundle_io
except ImportError as exc:
    print(
        "[ERROR] 未找到同目录下的共享模块 bundle_io.py，请将仓库中的 bundle_io.py 与 extract_maps.py 放在同一目录！\n"
        f"详细错误: {exc}",
        file=sys.stderr,
    )
    sys.exit(1)

# ========================== 配置区（直接修改或通过命令行参数覆盖） ==========================
BUNDLE_DIR = r"E:\w11\mxd\mxdclassic\Maplestory_Classic_Data\StreamingAssets\aa\w"  # .bundle 所在目录（或单个地图 .bundle 路径）
OUTPUT_DIR = r"./output/maps"  # 每张地图 UTF-8 JSON 输出目录
MINIMAP_PNG_DIR = r"./output/minimaps"  # 小地图 PNG 输出目录（仅 EXPORT_MINIMAP_PNG=True 时使用）
TARGET_MAP_IDS: Optional[List[str]] = None  # None=批量导出全部地图；也可指定列表如 ["100000000", "100010000"]
EXPORT_MINIMAP_PNG = True  # 是否导出小地图 PNG 贴图
RESOLVE_LINK_TERRAIN = True  # 当存在 info.link 时，是否自动补全继承自目标地图的地形/小地图/门/实体
ATTACH_STRING_NAMES = True  # 是否自动从 String 包关联地图名、区域名、怪物名、NPC 名
JSON_INDENT: Optional[int] = 2  # JSON 缩进空格数；设为 None 可输出紧凑格式减小体积
EXPORT_INDEX_FILE = True  # 是否在 OUTPUT_DIR 下额外生成全局索引 maps_index.json
# ======================================================================================

MAP_WZJSON_RE = re.compile(r"(?:^|/)map/map/map[^/]*/(\d{5,9})(?:\.img)?\.wzjson$", re.IGNORECASE)
FALLBACK_NUMERIC_WZJSON_RE = re.compile(r"(?:^|/)(\d{6,9})(?:\.img)?\.wzjson$", re.IGNORECASE)
MAP_SHEET_RE = re.compile(r"(?:^|/)map/map/map[^/]*/(\d{5,9})(?:\.img)?\.(?:asset|wzspritesheet)$", re.IGNORECASE)
PAGE_PNG_RE = re.compile(r"^(.+)_(\d+)\.png$", re.IGNORECASE)

PORTAL_TYPE_NAMES: Dict[int, str] = {
    0: "spawn",
    1: "invisible",
    2: "regular",
    3: "touch",
    4: "changable",
    5: "changable_invisible",
    6: "town_or_same_map_warp",
    7: "script",
    8: "script_invisible",
    9: "script_touch",
    10: "hidden_same_map",
    11: "script_hidden",
    12: "spring1",
    13: "spring2",
    14: "spring3",
}


def configure_console() -> None:
    """尽量避免 Windows GBK 控制台输出中文/符号时报错。"""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception as exc:
                print(f"[WARN] 控制台 UTF-8 设置失败: {type(exc).__name__}: {exc}", file=sys.stderr)


def import_unitypy():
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


def deref_obj(item: Any) -> Any:
    deref = getattr(item, "deref", None)
    return deref() if callable(deref) else item


def normalize_map_id(raw_id: Any) -> str:
    """将地图 ID 规整为 9 位前导零字符串（如 10000 -> '000010000'）；非纯数字原样返回。"""
    s = str(raw_id).strip()
    if s.isdigit():
        return s.zfill(9)
    return s


def try_int(val: Any) -> Any:
    """若字符串可无损转为 int 则返回 int，否则保留原值。"""
    if isinstance(val, bool):
        return val
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        s = val.strip()
        if s and (s.isdigit() or (s.startswith("-") and s[1:].isdigit())):
            try:
                return int(s)
            except ValueError:
                return val
    return val


def sort_key_num_then_str(val: Any) -> Tuple[int, Any]:
    iv = try_int(val)
    if isinstance(iv, int) and not isinstance(iv, bool):
        return (0, iv)
    return (1, str(val))


def serialize_value(val: Any) -> Any:
    """
    通用递归序列化兜底函数：
    完整保留原始字段名与数值类型（bool/int/float/str/dict/list），绝不丢弃任何未知节点。
    """
    if val is None or isinstance(val, (bool, int)):
        return val
    if isinstance(val, float):
        if math.isnan(val) or math.isinf(val):
            return str(val)
        return val
    if isinstance(val, str):
        return val
    if isinstance(val, (bytes, bytearray, memoryview)):
        return {"__bytes_hex__": bytes(val).hex()}
    if isinstance(val, dict):
        return {str(k): serialize_value(v) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [serialize_value(x) for x in val]
    if hasattr(val, "__dict__"):
        return {str(k): serialize_value(v) for k, v in vars(val).items() if not str(k).startswith("_")}
    return repr(val)


# ------------------------------ String 中文名称表加载 ------------------------------


class StringTables:
    """保存从 String 包加载的地图名、怪物名、NPC 名映射表（兼容前导零与去前导零双键查找）。"""

    def __init__(self) -> None:
        self.maps: Dict[str, Dict[str, Any]] = {}
        self.mobs: Dict[str, Dict[str, Any]] = {}
        self.npcs: Dict[str, Dict[str, Any]] = {}
        self.source_bundles: List[str] = []

    @staticmethod
    def _candidate_keys(raw_id: Any) -> List[str]:
        s = str(raw_id).strip()
        if not s:
            return []
        keys = [s]
        if s.isdigit():
            stripped = str(int(s))
            padded9 = s.zfill(9)
            padded7 = s.zfill(7)
            for cand in (stripped, padded9, padded7):
                if cand not in keys:
                    keys.append(cand)
        return keys

    def lookup_map(self, map_id: Any) -> Optional[Dict[str, Any]]:
        for k in self._candidate_keys(map_id):
            hit = self.maps.get(k)
            if hit is not None:
                return hit
        return None

    def lookup_mob_name(self, mob_id: Any) -> Optional[str]:
        for k in self._candidate_keys(mob_id):
            hit = self.mobs.get(k)
            if isinstance(hit, dict) and hit.get("name") is not None:
                return str(hit["name"])
            if isinstance(hit, str):
                return hit
        return None

    def lookup_npc_name(self, npc_id: Any) -> Optional[str]:
        for k in self._candidate_keys(npc_id):
            hit = self.npcs.get(k)
            if isinstance(hit, dict) and hit.get("name") is not None:
                return str(hit["name"])
            if isinstance(hit, str):
                return hit
        return None


def _read_text_asset_json(ref: Any) -> Any:
    obj = deref_obj(ref)
    inst = obj.parse_as_object() if hasattr(obj, "parse_as_object") else obj.read()
    script = getattr(inst, "m_Script", None)
    if script is None:
        script = getattr(inst, "script", None)
    if script is None:
        script = getattr(inst, "text", None)
    if isinstance(script, str):
        txt = script.lstrip("\ufeff")
    elif isinstance(script, (bytes, bytearray)):
        txt = bytes(script).decode("utf-8-sig")
    else:
        raise ValueError(f"无法读取 TextAsset 文本内容: type={type(script).__name__}")
    return json.loads(txt)


def load_string_tables(UnityPy: Any, string_bundles: List[Path]) -> StringTables:
    """自动从含 `WzAssets/Json/String/` 的 bundle 中加载 Map.json / Mob.json / Npc.json。"""
    tables = StringTables()
    for bp in string_bundles:
        env = None
        try:
            env = bundle_io.open_bundle_lazy(UnityPy, bp, include_resources=False)
            cdict = bundle_io.get_container_dict(env)
            loaded_any = False
            for raw_c, ref in cdict.items():
                cpath = str(raw_c).replace("\\", "/")
                low = cpath.lower()
                if not low.endswith(".json"):
                    continue
                stem = Path(cpath).stem.lower()
                if stem not in ("map", "mob", "npc"):
                    continue
                try:
                    parsed = _read_text_asset_json(ref)
                except Exception as exc:
                    print(f"[WARN] 解析字符串表 {cpath} ({bp.name}) 失败: {type(exc).__name__}: {exc}", file=sys.stderr)
                    continue
                if not isinstance(parsed, dict):
                    continue
                if stem == "map":
                    # 兼容扁平 {"10000": {...}} 或按大区分组 {"victoria": {"100000000": {...}}}
                    for k, v in parsed.items():
                        if isinstance(v, dict) and ("mapName" in v or "streetName" in v or "mapDesc" in v):
                            tables.maps[str(k)] = v
                        elif isinstance(v, dict):
                            for sub_k, sub_v in v.items():
                                if isinstance(sub_v, dict):
                                    tables.maps[str(sub_k)] = sub_v
                    loaded_any = True
                elif stem == "mob":
                    for k, v in parsed.items():
                        tables.mobs[str(k)] = v if isinstance(v, dict) else {"name": str(v)}
                    loaded_any = True
                elif stem == "npc":
                    for k, v in parsed.items():
                        tables.npcs[str(k)] = v if isinstance(v, dict) else {"name": str(v)}
                    loaded_any = True
            if loaded_any:
                tables.source_bundles.append(bp.name)
        except Exception as exc:
            print(f"[WARN] 读取字符串包 {bp.name} 失败，已跳过: {type(exc).__name__}: {exc}", file=sys.stderr)
        finally:
            bundle_io.close_bundle_env(env)
    return tables


# ------------------------------ 小地图 SpriteSheet / PNG 导出器 ------------------------------


class MinimapExporter:
    """
    惰性索引并按需裁切导出小地图 PNG：
      - 优先匹配 `SpriteSheet/.../Map/Map/Map*/<map_id>.asset` 中的 `miniMap/canvas` 矩形 + 配套 `<base>_<page>.png`
      - 自动处理 Unity 左下原点 -> PIL 左上原点 Y 轴翻转
      - 持有小容量 LRU 贴图页缓存，批量导出 3,850 张地图不爆内存
    """

    def __init__(self, UnityPy: Any, sheet_bundles: List[Path], include_resources: bool) -> None:
        self._UnityPy = UnityPy
        self._envs: List[Any] = []
        # map_id (9-digit) -> (env_idx, sheet_base_lower, asset_ref, bundle_name, container_path)
        self._sheet_by_map: Dict[str, Tuple[int, str, Any, str, str]] = {}
        # (env_idx, sheet_base_lower, page_idx) -> png_ref
        self._page_lookup: Dict[Tuple[int, str, int], Any] = {}
        # 兜底：独立 Texture2D/Sprite 命中 (map_id -> (env_idx, ref, container_path))
        self._direct_tex_by_map: Dict[str, Tuple[int, Any, str]] = {}
        self._page_cache: "OrderedDict[Tuple[int, str, int], Any]" = OrderedDict()
        self._max_page_cache = 4
        self._rect_cache: Dict[str, Optional[Tuple[int, int, int, int, int]]] = {}
        self._exported_png_cache: Dict[str, Tuple[Optional[str], Optional[List[int]]]] = {}

        for bp in sheet_bundles:
            env = None
            try:
                env = bundle_io.open_bundle_lazy(UnityPy, bp, include_resources=include_resources)
                env_idx = len(self._envs)
                self._envs.append(env)
                cdict = bundle_io.get_container_dict(env)
                for raw_c, ref in cdict.items():
                    cpath = str(raw_c).replace("\\", "/")
                    low = cpath.lower()
                    if low.endswith(".png"):
                        mp = PAGE_PNG_RE.match(low)
                        if mp:
                            self._page_lookup[(env_idx, mp.group(1), int(mp.group(2)))] = ref
                        if "minimap" in low:
                            dm = re.search(r"(\d{6,9})", low)
                            if dm:
                                self._direct_tex_by_map.setdefault(normalize_map_id(dm.group(1)), (env_idx, ref, cpath))
                        continue
                    ms = MAP_SHEET_RE.search(low)
                    if ms:
                        mid = normalize_map_id(ms.group(1))
                        if low.endswith(".wzspritesheet"):
                            base = low[: -len(".wzspritesheet")]
                        elif low.endswith(".asset"):
                            base = low[: -len(".asset")]
                        else:
                            base = low
                        self._sheet_by_map[mid] = (env_idx, base, ref, bp.name, cpath)
            except Exception as exc:
                print(f"[WARN] 加载小地图图集包 {bp.name} 失败，已跳过: {type(exc).__name__}: {exc}", file=sys.stderr)
                bundle_io.close_bundle_env(env)

    @property
    def indexed_map_count(self) -> int:
        return len(self._sheet_by_map)

    def has_minimap_asset(self, map_id: str) -> bool:
        mid = normalize_map_id(map_id)
        return mid in self._sheet_by_map or mid in self._direct_tex_by_map

    def _get_minimap_rect(self, map_id: str) -> Optional[Tuple[int, int, int, int, int]]:
        mid = normalize_map_id(map_id)
        if mid in self._rect_cache:
            return self._rect_cache[mid]
        info = self._sheet_by_map.get(mid)
        if info is None:
            self._rect_cache[mid] = None
            return None
        _, _, ref, bundle_name, cpath = info
        try:
            obj = deref_obj(ref)
            raw = obj.get_raw_data()
            rects = bundle_io.parse_unity_spritesheet_asset(raw)
        except Exception as exc:
            print(f"[WARN] 解析小地图 SpriteSheet 失败 ({cpath} @ {bundle_name}): {type(exc).__name__}: {exc}", file=sys.stderr)
            self._rect_cache[mid] = None
            return None

        rect = None
        for k, v in rects.items():
            if k.lower() == "minimap/canvas":
                rect = v
                break
        if rect is None:
            for k, v in rects.items():
                if k.lower().endswith("minimap/canvas") or "minimap" in k.lower():
                    rect = v
                    break
        self._rect_cache[mid] = rect
        return rect

    def _get_page_image(self, env_idx: int, sheet_base_lower: str, page_idx: int) -> Any:
        key = (env_idx, sheet_base_lower, int(page_idx))
        cached = self._page_cache.get(key)
        if cached is not None:
            self._page_cache.move_to_end(key)
            return cached
        ref = self._page_lookup.get(key)
        if ref is None:
            return None
        obj = deref_obj(ref)
        inst = obj.parse_as_object() if hasattr(obj, "parse_as_object") else obj.read()
        img = getattr(inst, "image", None)
        if img is None:
            return None
        rgba = img if img.mode == "RGBA" else img.convert("RGBA")
        self._page_cache[key] = rgba
        while len(self._page_cache) > self._max_page_cache:
            self._page_cache.popitem(last=False)
        return rgba

    def export_png(
        self,
        source_map_id: str,
        png_output_dir: Path,
        json_output_dir: Path,
        *,
        do_write_png: bool,
    ) -> Tuple[Optional[str], Optional[List[int]]]:
        """
        读取并可选导出小地图 PNG。
        返回: (相对或绝对 png_file 路径字符串 / None, [page, x, y, w, h] / None)
        """
        mid = normalize_map_id(source_map_id)
        if mid in self._exported_png_cache:
            return self._exported_png_cache[mid]

        rect = self._get_minimap_rect(mid)
        rect_list = list(rect) if rect is not None else None
        if not do_write_png:
            res = (None, rect_list)
            self._exported_png_cache[mid] = res
            return res

        cropped = None
        if rect is not None and mid in self._sheet_by_map:
            env_idx, sheet_base, _, bundle_name, cpath = self._sheet_by_map[mid]
            page_idx, rx, ry, rw, rh = rect
            if rw > 0 and rh > 0:
                try:
                    page_img = self._get_page_image(env_idx, sheet_base, page_idx)
                    if page_img is not None:
                        pw, ph = page_img.size
                        if 0 <= rx and 0 <= ry and rx + rw <= pw and ry + rh <= ph:
                            cropped = page_img.crop((rx, ph - (ry + rh), rx + rw, ph - ry)).copy()
                        else:
                            print(
                                f"[WARN] 小地图裁切矩形越界 ({mid}: rect={rect}, page={pw}x{ph})",
                                file=sys.stderr,
                            )
                    else:
                        print(
                            f"[WARN] 未找到小地图配套贴图页 ({mid}: {sheet_base}_{page_idx}.png @ {bundle_name})",
                            file=sys.stderr,
                        )
                except Exception as exc:
                    print(
                        f"[WARN] 导出小地图 PNG 失败 ({mid} @ {cpath}): {type(exc).__name__}: {exc}",
                        file=sys.stderr,
                    )
        elif mid in self._direct_tex_by_map:
            _, ref, cpath = self._direct_tex_by_map[mid]
            try:
                obj = deref_obj(ref)
                inst = obj.parse_as_object() if hasattr(obj, "parse_as_object") else obj.read()
                img = getattr(inst, "image", None)
                if img is not None:
                    cropped = img if img.mode == "RGBA" else img.convert("RGBA")
                    rect_list = [0, 0, 0, cropped.width, cropped.height]
            except Exception as exc:
                print(
                    f"[WARN] 导出独立小地图贴图失败 ({mid} @ {cpath}): {type(exc).__name__}: {exc}",
                    file=sys.stderr,
                )

        if cropped is None:
            res = (None, rect_list)
            self._exported_png_cache[mid] = res
            return res

        png_output_dir.mkdir(parents=True, exist_ok=True)
        out_png = png_output_dir / f"{mid}.png"
        try:
            cropped.save(out_png, format="PNG")
            try:
                rel = out_png.resolve().relative_to(json_output_dir.resolve().parent).as_posix()
            except ValueError:
                rel = str(out_png.resolve())
            res = (rel, rect_list)
        except Exception as exc:
            print(f"[WARN] 保存小地图 PNG 文件失败 ({out_png}): {type(exc).__name__}: {exc}", file=sys.stderr)
            res = (None, rect_list)

        self._exported_png_cache[mid] = res
        return res

    def close(self) -> None:
        self._page_cache.clear()
        for env in self._envs:
            bundle_io.close_bundle_env(env)
        self._envs.clear()


# ------------------------------ 地图字段结构化抽取（零遗漏） ------------------------------


def extract_footholds(fh_node: Any) -> Tuple[List[Dict[str, Any]], int, Dict[str, Any]]:
    """
    解析 3 层（或兼容 2 层）foothold 树为扁平列表，保留全部原始物理字段，绝不丢弃竖直墙体。
    返回: (footholds_list, wall_count, unexpected_extra_dict)
    """
    footholds: List[Dict[str, Any]] = []
    wall_count = 0
    unexpected: Dict[str, Any] = {}

    if not isinstance(fh_node, dict):
        return footholds, wall_count, ({"raw": serialize_value(fh_node)} if fh_node is not None else {})

    def append_leaf(layer_key: Any, group_key: Any, fh_key: Any, leaf: Dict[str, Any]) -> None:
        nonlocal wall_count
        item: Dict[str, Any] = {
            "id": try_int(fh_key),
            "layer": try_int(layer_key),
            "group": try_int(group_key),
        }
        # 完整保留叶子节点所有原始键与类型（x1/y1/x2/y2/prev/next/piece/forbidFallDown/force 等）
        for k, v in leaf.items():
            item[str(k)] = serialize_value(v)
        x1 = item.get("x1")
        x2 = item.get("x2")
        is_wall = bool(x1 is not None and x2 is not None and x1 == x2)
        item["is_wall"] = is_wall
        if is_wall:
            wall_count += 1
        footholds.append(item)

    for layer_k, layer_v in sorted(fh_node.items(), key=lambda kv: sort_key_num_then_str(kv[0])):
        if not isinstance(layer_v, dict):
            unexpected[str(layer_k)] = serialize_value(layer_v)
            continue
        for group_k, group_v in sorted(layer_v.items(), key=lambda kv: sort_key_num_then_str(kv[0])):
            if not isinstance(group_v, dict):
                unexpected[f"{layer_k}/{group_k}"] = serialize_value(group_v)
                continue
            # 兼容 2 层嵌套（直接含 x1/x2）与标准 3 层嵌套（layer -> group -> fh_id）
            if "x1" in group_v or "x2" in group_v:
                append_leaf(layer_k, None, group_k, group_v)
            else:
                for fh_k, fh_v in sorted(group_v.items(), key=lambda kv: sort_key_num_then_str(kv[0])):
                    if isinstance(fh_v, dict):
                        append_leaf(layer_k, group_k, fh_k, fh_v)
                    else:
                        unexpected[f"{layer_k}/{group_k}/{fh_k}"] = serialize_value(fh_v)

    return footholds, wall_count, unexpected


def extract_ladder_ropes(lr_node: Any) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """解析 ladderRope 节点，保留 x/y1/y2/l/uf/page/piece 及全部未知字段。"""
    items: List[Dict[str, Any]] = []
    unexpected: Dict[str, Any] = {}
    if not isinstance(lr_node, dict):
        return items, ({"raw": serialize_value(lr_node)} if lr_node is not None else {})

    for key, val in sorted(lr_node.items(), key=lambda kv: sort_key_num_then_str(kv[0])):
        if not isinstance(val, dict):
            unexpected[str(key)] = serialize_value(val)
            continue
        entry: Dict[str, Any] = {"id": try_int(key)}
        for k, v in val.items():
            entry[str(k)] = serialize_value(v)
        l_val = entry.get("l")
        if l_val == 1:
            entry["kind"] = "ladder"
        elif l_val == 0:
            entry["kind"] = "rope"
        items.append(entry)
    return items, unexpected


def extract_portals(pt_node: Any, strings: StringTables) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """解析 portal 节点，保留 pn/pt/x/y/tm/tn/script 及全部扩展字段，可选关联目标地图名。"""
    items: List[Dict[str, Any]] = []
    unexpected: Dict[str, Any] = {}
    if not isinstance(pt_node, dict):
        return items, ({"raw": serialize_value(pt_node)} if pt_node is not None else {})

    for key, val in sorted(pt_node.items(), key=lambda kv: sort_key_num_then_str(kv[0])):
        if not isinstance(val, dict):
            unexpected[str(key)] = serialize_value(val)
            continue
        entry: Dict[str, Any] = {"id": try_int(key)}
        for k, v in val.items():
            entry[str(k)] = serialize_value(v)
        pt = entry.get("pt")
        if isinstance(pt, int) and pt in PORTAL_TYPE_NAMES:
            entry["pt_name"] = PORTAL_TYPE_NAMES[pt]
        tm = entry.get("tm")
        if tm is not None and str(tm) != "999999999":
            tm_info = strings.lookup_map(tm)
            if tm_info:
                st = tm_info.get("streetName") or ""
                mn = tm_info.get("mapName") or ""
                entry["tm_name"] = f"{st} - {mn}".strip(" -") if (st or mn) else None
        items.append(entry)
    return items, unexpected


def extract_life(
    life_node: Any,
    strings: StringTables,
) -> Tuple[Dict[str, List[Dict[str, Any]]], Dict[str, Any]]:
    """解析 life 节点，按 type 区分 mobs ('m') / npcs ('n') / other，保留全部原始字段并关联中文名。"""
    mobs: List[Dict[str, Any]] = []
    npcs: List[Dict[str, Any]] = []
    other: List[Dict[str, Any]] = []
    unexpected: Dict[str, Any] = {}

    if not isinstance(life_node, dict):
        return (
            {"mobs": mobs, "npcs": npcs, "other": other},
            ({"raw": serialize_value(life_node)} if life_node is not None else {}),
        )

    for key, val in sorted(life_node.items(), key=lambda kv: sort_key_num_then_str(kv[0])):
        if not isinstance(val, dict):
            unexpected[str(key)] = serialize_value(val)
            continue
        entry: Dict[str, Any] = {"life_index": try_int(key)}
        for k, v in val.items():
            entry[str(k)] = serialize_value(v)

        raw_id = entry.get("id")
        if raw_id is not None:
            id_int = try_int(raw_id)
            if isinstance(id_int, int):
                entry["id_int"] = id_int

        ltype = str(entry.get("type", "")).lower()
        if ltype == "m":
            if raw_id is not None:
                mname = strings.lookup_mob_name(raw_id)
                if mname is not None:
                    entry["name"] = mname
            mobs.append(entry)
        elif ltype == "n":
            if raw_id is not None:
                nname = strings.lookup_npc_name(raw_id)
                if nname is not None:
                    entry["name"] = nname
            npcs.append(entry)
        else:
            other.append(entry)

    return {"mobs": mobs, "npcs": npcs, "other": other}, unexpected


def compute_foothold_bounds(footholds: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    xs: List[Any] = []
    ys: List[Any] = []
    for fh in footholds:
        for k in ("x1", "x2"):
            v = fh.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                xs.append(v)
        for k in ("y1", "y2"):
            v = fh.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                ys.append(v)
    if not xs or not ys:
        return None
    return {"min_x": min(xs), "max_x": max(xs), "min_y": min(ys), "max_y": max(ys)}


def build_minimap_dict(
    mm_node: Any,
    source_map_id: str,
    png_file: Optional[str],
    canvas_rect: Optional[List[int]],
) -> Optional[Dict[str, Any]]:
    if not isinstance(mm_node, dict) or not mm_node:
        if png_file is None and canvas_rect is None:
            return None
        mm_out: Dict[str, Any] = {}
    else:
        mm_out = serialize_value(mm_node)

    mag = mm_out.get("mag")
    if isinstance(mag, int) and 0 <= mag <= 16:
        mm_out["scale"] = 1 << mag

    if canvas_rect is not None:
        mm_out["canvas_rect"] = canvas_rect
        if len(canvas_rect) >= 5:
            mm_out["canvas_width"] = canvas_rect[3]
            mm_out["canvas_height"] = canvas_rect[4]
    mm_out["png_file"] = png_file
    mm_out["source_map_id"] = source_map_id
    return mm_out


def compute_minimap_world_bounds(mm_out: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not isinstance(mm_out, dict):
        return None
    w = mm_out.get("width")
    h = mm_out.get("height")
    cx = mm_out.get("centerX")
    cy = mm_out.get("centerY")
    if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (w, h, cx, cy)):
        return {
            "left": -cx,
            "right": w - cx,
            "top": -cy,
            "bottom": h - cy,
        }
    return None


# ------------------------------ 地图源索引与 Link 链解析 ------------------------------


class MapSourceStore:
    """管理全部地图 `.wzjson` 的惰性解码与小型 LRU 缓存（高效支持 `info.link` 地形复用）。"""

    def __init__(self, UnityPy: Any, map_bundles: List[Path]) -> None:
        self._envs: List[Any] = []
        # map_id (9-digit) -> (bundle_name, container_path, ref)
        self.entries: Dict[str, Tuple[str, str, Any]] = {}
        self._decode_cache: "OrderedDict[str, Tuple[Dict[str, Any], Optional[int]]]" = OrderedDict()
        self._max_cache = 256

        for bp in map_bundles:
            env = None
            try:
                env = bundle_io.open_bundle_lazy(UnityPy, bp, include_resources=False)
                self._envs.append(env)
                cdict = bundle_io.get_container_dict(env)
                for raw_c, ref in cdict.items():
                    cpath = str(raw_c).replace("\\", "/")
                    low = cpath.lower()
                    if not low.endswith(".wzjson"):
                        continue
                    if "/back/" in low or "/obj/" in low or "/tile/" in low:
                        continue
                    m = MAP_WZJSON_RE.search(low)
                    if m is None and "/map/" in low:
                        m = FALLBACK_NUMERIC_WZJSON_RE.search(low)
                    if m is not None:
                        mid = normalize_map_id(m.group(1))
                        self.entries[mid] = (bp.name, cpath, ref)
            except Exception as exc:
                print(f"[ERROR] 打开地图包 {bp.name} 失败，已跳过: {type(exc).__name__}: {exc}", file=sys.stderr)
                bundle_io.close_bundle_env(env)

    def decode_map(self, map_id: str) -> Tuple[Dict[str, Any], Optional[int]]:
        mid = normalize_map_id(map_id)
        cached = self._decode_cache.get(mid)
        if cached is not None:
            self._decode_cache.move_to_end(mid)
            return cached
        bundle_name, cpath, ref = self.entries[mid]
        obj = deref_obj(ref)
        raw = obj.get_raw_data()
        decoded, ver = bundle_io.decode_wzjs_from_raw(raw)
        if not isinstance(decoded, dict):
            raise ValueError(f"{cpath} ({bundle_name}) 解码结果不是 dict，实际为 {type(decoded).__name__}")
        res = (decoded, ver)
        self._decode_cache[mid] = res
        while len(self._decode_cache) > self._max_cache:
            self._decode_cache.popitem(last=False)
        return res

    def resolve_link_chain(self, map_id: str, max_depth: int = 8) -> List[str]:
        """沿 info.link 追踪复用链（自动防环），返回目标地图 ID 列表（不含自身）。"""
        chain: List[str] = []
        visited: Set[str] = {normalize_map_id(map_id)}
        cur_id = normalize_map_id(map_id)
        for _ in range(max_depth):
            if cur_id not in self.entries:
                break
            raw_dict, _ = self.decode_map(cur_id)
            info = raw_dict.get("info")
            if not isinstance(info, dict) or not info.get("link"):
                break
            nxt = normalize_map_id(info["link"])
            if nxt in visited or nxt not in self.entries:
                break
            chain.append(nxt)
            visited.add(nxt)
            cur_id = nxt
        return chain

    def close(self) -> None:
        self._decode_cache.clear()
        for env in self._envs:
            bundle_io.close_bundle_env(env)
        self._envs.clear()


def _find_key_ci(d: Dict[str, Any], target_lower: str) -> Optional[str]:
    for k in d.keys():
        if str(k).lower() == target_lower:
            return str(k)
    return None


def extract_single_map(
    map_id: str,
    store: MapSourceStore,
    strings: StringTables,
    minimap_exporter: Optional[MinimapExporter],
    *,
    resolve_link: bool,
    export_png: bool,
    png_output_dir: Path,
    json_output_dir: Path,
) -> Dict[str, Any]:
    """全量提取单张地图并返回完整 JSON dict。"""
    mid = normalize_map_id(map_id)
    bundle_name, cpath, _ = store.entries[mid]
    raw_map, wzjs_ver = store.decode_map(mid)

    own_info = raw_map.get("info") if isinstance(raw_map.get("info"), dict) else {}
    raw_link_val = own_info.get("link")
    link_chain: List[str] = []
    inherited_sections: List[str] = []
    linked_dicts: List[Tuple[str, Dict[str, Any]]] = []

    if resolve_link and raw_link_val:
        link_chain = store.resolve_link_chain(mid)
        for tid in link_chain:
            tdict, _ = store.decode_map(tid)
            linked_dicts.append((tid, tdict))

    def get_section_with_link(section_lower: str) -> Tuple[Optional[str], Any, str]:
        """优先取本地图的节点；若不存在/为空且开启 link 继承，则沿 link 链查找。"""
        k_own = _find_key_ci(raw_map, section_lower)
        v_own = raw_map.get(k_own) if k_own is not None else None
        if isinstance(v_own, dict) and v_own:
            return k_own, v_own, mid
        if linked_dicts:
            for tid, tdict in linked_dicts:
                k_t = _find_key_ci(tdict, section_lower)
                v_t = tdict.get(k_t) if k_t is not None else None
                if isinstance(v_t, dict) and v_t:
                    inherited_sections.append(section_lower)
                    return k_t, v_t, tid
        return k_own, v_own, mid

    k_mm, mm_node, mm_src_id = get_section_with_link("minimap")
    k_fh, fh_node, fh_src_id = get_section_with_link("foothold")
    k_lr, lr_node, _ = get_section_with_link("ladderrope")
    k_pt, pt_node, _ = get_section_with_link("portal")
    k_lf, lf_node, _ = get_section_with_link("life")

    # 1. 中文名称关联
    names_inherited_from: Optional[str] = None
    str_entry = strings.lookup_map(mid)
    if str_entry is None and linked_dicts:
        for tid, _ in linked_dicts:
            str_entry = strings.lookup_map(tid)
            if str_entry is not None:
                names_inherited_from = tid
                break
    names_block: Dict[str, Any] = {
        "streetName": None,
        "mapName": None,
        "mapDesc": None,
    }
    if names_inherited_from is not None:
        names_block["inherited_from"] = names_inherited_from
    if isinstance(str_entry, dict):
        names_block["streetName"] = str_entry.get("streetName")
        names_block["mapName"] = str_entry.get("mapName")
        names_block["mapDesc"] = str_entry.get("mapDesc")
        names_extra = {
            str(k): serialize_value(v)
            for k, v in str_entry.items()
            if k not in ("streetName", "mapName", "mapDesc")
        }
        if names_extra:
            names_block["extra"] = names_extra

    # 2. 平台、绳梯、传送门、实体刷怪点
    footholds, wall_count, fh_unexpected = extract_footholds(fh_node)
    ladder_ropes, lr_unexpected = extract_ladder_ropes(lr_node)
    portals, pt_unexpected = extract_portals(pt_node, strings)
    life_data, lf_unexpected = extract_life(lf_node, strings)

    # 3. 小地图参数与贴图 PNG 导出
    png_file = None
    canvas_rect = None
    effective_mm_img_src = mm_src_id
    if minimap_exporter is not None:
        if not minimap_exporter.has_minimap_asset(effective_mm_img_src):
            for tid in link_chain:
                if minimap_exporter.has_minimap_asset(tid):
                    effective_mm_img_src = tid
                    break
        if minimap_exporter.has_minimap_asset(effective_mm_img_src):
            png_file, canvas_rect = minimap_exporter.export_png(
                effective_mm_img_src,
                png_output_dir,
                json_output_dir,
                do_write_png=export_png,
            )

    minimap_block = build_minimap_dict(mm_node, effective_mm_img_src, png_file, canvas_rect)

    # 4. 边界参数（优先保留自身 VR*/MR*，缺失时可查看 link 目标与 miniMap/foothold 推导边界）
    def pick_bound(field_name: str) -> Any:
        if field_name in own_info:
            return serialize_value(own_info[field_name])
        for _, tdict in linked_dicts:
            tinfo = tdict.get("info")
            if isinstance(tinfo, dict) and field_name in tinfo:
                return serialize_value(tinfo[field_name])
        return None

    bounds_block: Dict[str, Any] = {
        "VRLeft": pick_bound("VRLeft"),
        "VRRight": pick_bound("VRRight"),
        "VRTop": pick_bound("VRTop"),
        "VRBottom": pick_bound("VRBottom"),
        "VRLimit": pick_bound("VRLimit"),
        "MRLeft": pick_bound("MRLeft"),
        "MRRight": pick_bound("MRRight"),
        "MRTop": pick_bound("MRTop"),
        "MRBottom": pick_bound("MRBottom"),
        "minimap_world_bounds": compute_minimap_world_bounds(minimap_block),
        "foothold_bounds": compute_foothold_bounds(footholds),
    }

    # 5. 未知字段兜底：原地图所有未单独归类的顶层节点（如 0~7、back、reactor、ToolTip、seat、noSkill、user、rectInfo 等）
    handled_top_keys = {k for k in ("info", k_mm, k_fh, k_lr, k_pt, k_lf) if k is not None}
    extra_block: Dict[str, Any] = {}
    for tk, tv in raw_map.items():
        if str(tk) in handled_top_keys:
            continue
        extra_block[str(tk)] = serialize_value(tv)
    if fh_unexpected:
        extra_block["_foothold_unexpected"] = fh_unexpected
    if lr_unexpected:
        extra_block["_ladderRope_unexpected"] = lr_unexpected
    if pt_unexpected:
        extra_block["_portal_unexpected"] = pt_unexpected
    if lf_unexpected:
        extra_block["_life_unexpected"] = lf_unexpected

    # 6. 汇总输出对象（完整保留原始 info 字段）
    has_minimap = minimap_block is not None
    has_minimap_png = bool(png_file)
    map_doc: Dict[str, Any] = {
        "map_id": mid,
        "map_id_int": try_int(mid),
        "source_bundle": bundle_name,
        "source_path": cpath,
        "wzjs_version": wzjs_ver,
        "names": names_block,
        "link": {
            "target_raw": serialize_value(raw_link_val),
            "resolved_chain": link_chain,
            "effective_terrain_map_id": fh_src_id,
            "inherited_sections": sorted(set(inherited_sections)),
        },
        "bounds": bounds_block,
        "info": serialize_value(own_info),
        "miniMap": minimap_block,
        "foothold": footholds,
        "ladderRope": ladder_ropes,
        "portal": portals,
        "life": life_data,
        "stats": {
            "foothold_count": len(footholds),
            "wall_foothold_count": wall_count,
            "ladder_rope_count": len(ladder_ropes),
            "portal_count": len(portals),
            "mob_spawn_count": len(life_data["mobs"]),
            "npc_count": len(life_data["npcs"]),
            "other_life_count": len(life_data["other"]),
            "has_minimap": has_minimap,
            "has_minimap_png": has_minimap_png,
        },
        "extra": extra_block,
    }
    return map_doc


# ------------------------------ Bundle 自动发现与主流程 ------------------------------


def discover_relevant_bundles(
    UnityPy: Any,
    bundle_input: Path,
) -> Tuple[List[Path], List[Path], List[Path], List[str]]:
    """
    自动分类发现目录（或单文件）中的：
      - map_bundles: 含 `WzAssets/Json/Map/Map/` 的 `.wzjson` 地图包
      - string_bundles: 含 `WzAssets/Json/String/` 的名称表包
      - minimap_sheet_bundles: 含 `WzAssets/SpriteSheet/.../Map/Map/` 或小地图贴图的视觉包
      - skipped_errors: 损坏/加密/不可读文件的清晰错误记录（绝不静默吞错）
    """
    if bundle_input.is_file():
        candidates = [bundle_input]
    elif bundle_input.is_dir():
        candidates = sorted(bundle_input.rglob("*.bundle"))
    else:
        raise FileNotFoundError(f"输入路径不存在: {bundle_input}")

    map_bundles: List[Path] = []
    string_bundles: List[Path] = []
    minimap_sheet_bundles: List[Path] = []
    skipped_errors: List[str] = []

    for bp in candidates:
        low_name = bp.name.lower()
        # 跳过明显无关的超大音频/角色/技能/怪物包，大幅加速启动
        if bundle_input.is_dir() and low_name.startswith(("sound_", "monoscripts_", "unitybuiltinassets_", "prefab_")):
            continue

        env = None
        try:
            env = bundle_io.open_bundle_lazy(UnityPy, bp, include_resources=False)
            cdict = bundle_io.get_container_dict(env)
            if not cdict:
                continue

            has_map_json = False
            has_string = False
            has_map_sheet = False

            # 先抽样前 30 个键快速分类，若命中 Map 目录再确认是否包含数值地图
            for raw_k in cdict.keys():
                kl = str(raw_k).replace("\\", "/").lower()
                if not has_map_json and MAP_WZJSON_RE.search(kl):
                    has_map_json = True
                if not has_string and "wzassets/json/string/" in kl and kl.endswith(".json"):
                    has_string = True
                if not has_map_sheet and (MAP_SHEET_RE.search(kl) or ("minimap" in kl and kl.endswith(".png"))):
                    has_map_sheet = True
                if has_map_json and has_string and has_map_sheet:
                    break

            if has_map_json:
                map_bundles.append(bp)
            if has_string:
                string_bundles.append(bp)
            if has_map_sheet:
                minimap_sheet_bundles.append(bp)
        except Exception as exc:
            msg = f"{bp.name}: {type(exc).__name__}: {exc}"
            skipped_errors.append(msg)
            print(f"[ERROR] 跳过损坏/不可解包文件 {msg}", file=sys.stderr)
        finally:
            bundle_io.close_bundle_env(env)

    return map_bundles, string_bundles, minimap_sheet_bundles, skipped_errors


def format_map_summary_line(doc: Dict[str, Any]) -> str:
    """格式化单行地图导出摘要：地图 ID/名 | 平台数 | 绳梯数 | 传送门数 | 刷怪点数 | 是否有小地图。"""
    mid = doc["map_id"]
    names = doc.get("names") or {}
    st = names.get("streetName") or ""
    mn = names.get("mapName") or ""
    full_name = f"{st} - {mn}".strip(" -") if (st or mn) else "未命名"

    link_info = doc.get("link") or {}
    link_tag = ""
    if link_info.get("target_raw"):
        link_tag = f" [link->{link_info['target_raw']}]"

    stats = doc["stats"]
    mm = doc.get("miniMap")
    if stats["has_minimap"]:
        if stats["has_minimap_png"] and isinstance(mm, dict) and mm.get("canvas_width") and mm.get("canvas_height"):
            mm_str = f"有 (PNG {mm['canvas_width']}x{mm['canvas_height']})"
        elif stats["has_minimap_png"]:
            mm_str = "有 (含PNG)"
        else:
            mm_str = "有 (无PNG)"
    else:
        mm_str = "无"

    return (
        f"[OK] {mid} ({full_name}){link_tag} | "
        f"平台: {stats['foothold_count']} (墙:{stats['wall_foothold_count']}) | "
        f"绳梯: {stats['ladder_rope_count']} | "
        f"传送门: {stats['portal_count']} | "
        f"刷怪点: {stats['mob_spawn_count']} (NPC:{stats['npc_count']}) | "
        f"小地图: {mm_str}"
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Unity .bundle 地图数据全量提取工具（UTF-8 JSON + 小地图 PNG）")
    parser.add_argument("--bundle-dir", default=BUNDLE_DIR, help=".bundle 目录路径或单个地图 .bundle 路径")
    parser.add_argument("--output-dir", default=OUTPUT_DIR, help="地图 JSON 输出目录")
    parser.add_argument("--minimap-dir", default=MINIMAP_PNG_DIR, help="小地图 PNG 输出目录")
    parser.add_argument("--map-ids", default=None, help="逗号分隔的指定地图 ID（如 100000000,100010000）；不传则按顶部配置/批量全量")
    parser.add_argument("--no-png", action="store_true", help="不导出小地图 PNG（覆盖顶部 EXPORT_MINIMAP_PNG）")
    parser.add_argument("--export-png", action="store_true", help="强制导出小地图 PNG")
    parser.add_argument("--no-resolve-link", action="store_true", help="不沿 info.link 自动继承地形数据")
    parser.add_argument("--no-names", action="store_true", help="不加载 String 包关联中文名称")
    parser.add_argument("--compact", action="store_true", help="输出紧凑 JSON（无缩进，显著减小文件体积）")
    parser.add_argument("--no-index", action="store_true", help="不生成总索引 maps_index.json")
    return parser.parse_args()


def main() -> int:
    configure_console()
    args = parse_args()

    t0 = time.perf_counter()
    UnityPy = import_unitypy()

    bundle_input = Path(args.bundle_dir).expanduser()
    json_output_dir = Path(args.output_dir).expanduser()
    png_output_dir = Path(args.minimap_dir).expanduser()

    export_png = EXPORT_MINIMAP_PNG
    if args.no_png:
        export_png = False
    elif args.export_png:
        export_png = True

    resolve_link = RESOLVE_LINK_TERRAIN and (not args.no_resolve_link)
    attach_names = ATTACH_STRING_NAMES and (not args.no_names)
    json_indent = None if args.compact else JSON_INDENT
    export_index = EXPORT_INDEX_FILE and (not args.no_index)

    target_ids: Optional[List[str]] = None
    if args.map_ids is not None:
        target_ids = [normalize_map_id(x) for x in args.map_ids.split(",") if x.strip()]
    elif TARGET_MAP_IDS:
        target_ids = [normalize_map_id(x) for x in TARGET_MAP_IDS if str(x).strip()]

    print(f"[INFO] UnityPy 版本: {getattr(UnityPy, '__version__', 'unknown')}")
    print(f"[INFO] 扫描目录: {bundle_input}")
    print(
        f"[INFO] 配置: 模式={'指定地图(' + str(len(target_ids)) + '张)' if target_ids else '全量批量'} | "
        f"导出小地图PNG={export_png} | 解析link继承={resolve_link} | 关联中文名称表={attach_names}"
    )

    try:
        map_bundles, string_bundles, sheet_bundles, skipped_bundle_errors = discover_relevant_bundles(
            UnityPy, bundle_input
        )
    except FileNotFoundError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2

    if not map_bundles:
        print(f"[ERROR] 在 {bundle_input} 中未找到包含数值地图 `.wzjson` 的 `.bundle` 文件！", file=sys.stderr)
        return 1

    print(f"[INFO] 已定位地图包 ({len(map_bundles)}): {[p.name for p in map_bundles]}")
    print(f"[INFO] 已定位名称包 ({len(string_bundles)}): {[p.name for p in string_bundles]}")
    print(f"[INFO] 已定位小地图图集包 ({len(sheet_bundles)}): {[p.name for p in sheet_bundles]}")

    strings = load_string_tables(UnityPy, string_bundles) if (attach_names and string_bundles) else StringTables()
    if attach_names:
        print(
            f"[INFO] 名称表加载完成: 地图名={len(strings.maps)} 条 | 怪物名={len(strings.mobs)} 条 | NPC名={len(strings.npcs)} 条"
        )

    store = MapSourceStore(UnityPy, map_bundles)
    minimap_exporter: Optional[MinimapExporter] = None
    if sheet_bundles:
        minimap_exporter = MinimapExporter(UnityPy, sheet_bundles, include_resources=export_png)
        print(f"[INFO] 小地图图集索引完成: 共 {minimap_exporter.indexed_map_count} 张地图包含 SpriteSheet")

    try:
        all_map_ids = sorted(store.entries.keys())
        print(f"[INFO] 共索引到 {len(all_map_ids)} 张地图，开始导出到 {json_output_dir.resolve()} ...")

        if target_ids is not None:
            missing_ids = [mid for mid in target_ids if mid not in store.entries]
            if missing_ids:
                print(f"[WARN] 以下指定地图 ID 未在 bundle 中找到: {missing_ids}", file=sys.stderr)
            work_ids = [mid for mid in target_ids if mid in store.entries]
        else:
            work_ids = all_map_ids

        if not work_ids:
            print("[ERROR] 没有可导出的目标地图！", file=sys.stderr)
            return 1

        json_output_dir.mkdir(parents=True, exist_ok=True)
        index_rows: List[Dict[str, Any]] = []
        exported_ok = 0
        exported_err = 0
        png_exported_set: Set[str] = set()
        map_errors: List[str] = []

        for mid in work_ids:
            try:
                doc = extract_single_map(
                    mid,
                    store,
                    strings,
                    minimap_exporter,
                    resolve_link=resolve_link,
                    export_png=export_png,
                    png_output_dir=png_output_dir,
                    json_output_dir=json_output_dir,
                )
                out_json = json_output_dir / f"{mid}.json"
                with out_json.open("w", encoding="utf-8") as f:
                    json.dump(doc, f, ensure_ascii=False, indent=json_indent, allow_nan=False)

                exported_ok += 1
                mm = doc.get("miniMap")
                if isinstance(mm, dict) and mm.get("png_file"):
                    png_exported_set.add(str(mm["png_file"]))

                print(format_map_summary_line(doc))

                if export_index:
                    portal_targets = sorted(
                        {
                            normalize_map_id(p["tm"])
                            for p in doc["portal"]
                            if p.get("tm") is not None and str(p["tm"]) != "999999999"
                        }
                    )
                    index_rows.append(
                        {
                            "map_id": mid,
                            "streetName": doc["names"].get("streetName"),
                            "mapName": doc["names"].get("mapName"),
                            "town": doc["info"].get("town"),
                            "link": doc["link"].get("target_raw"),
                            "stats": doc["stats"],
                            "minimap_png": mm.get("png_file") if isinstance(mm, dict) else None,
                            "portal_targets": portal_targets,
                            "json_file": f"{mid}.json",
                        }
                    )
            except Exception as exc:
                exported_err += 1
                err_msg = f"{mid}: {type(exc).__name__}: {exc}"
                map_errors.append(err_msg)
                print(f"[ERROR] 导出地图失败 {err_msg}", file=sys.stderr)

        if export_index:
            index_path = json_output_dir / "maps_index.json"
            index_payload = {
                "total_maps": len(index_rows),
                "exported_ok": exported_ok,
                "exported_err": exported_err,
                "unique_minimap_pngs": len(png_exported_set),
                "source_map_bundles": [p.name for p in map_bundles],
                "source_string_bundles": strings.source_bundles,
                "source_sheet_bundles": [p.name for p in sheet_bundles],
                "maps": index_rows,
            }
            with index_path.open("w", encoding="utf-8") as f:
                json.dump(index_payload, f, ensure_ascii=False, indent=2, allow_nan=False)
            print(f"\n[INFO] 已生成总索引: {index_path.resolve()}")

        elapsed = time.perf_counter() - t0
        print(
            f"\n[DONE] 全量提取完成！耗时 {elapsed:.2f}s | 成功: {exported_ok} 张 | 失败: {exported_err} 张 | "
            f"小地图 PNG: {len(png_exported_set)} 张 | 跳过损坏包: {len(skipped_bundle_errors)} 个"
        )
        if map_errors:
            print("[WARN] 失败地图列表（前 20 条）:", file=sys.stderr)
            for em in map_errors[:20]:
                print(f"  - {em}", file=sys.stderr)
        return 0 if exported_ok > 0 else 1
    finally:
        store.close()
        if minimap_exporter is not None:
            minimap_exporter.close()


if __name__ == "__main__":
    raise SystemExit(main())
