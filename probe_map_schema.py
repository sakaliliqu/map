#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
地图专项结构探测脚本（精确定位 Map WZJS / String 表 / 小地图贴图）
===================================================================
用途：
    跳过无关的 Back/Character/Sound 包，直接针对：
      1. 含 `WzAssets/Json/Map/` 的 bundle：列出深层目录分布，扫描一批真实数值地图 `.wzjson`，
         统计全量顶层键与 `info` / `miniMap` / `foothold` / `ladderRope` / `portal` / `life` 等
         子节点的真实字段名并集、类型与典型示例；
      2. 含 `WzAssets/Json/String/` 的 bundle：列出全部名称表并打印 Map/Mob/Npc 表真实结构；
      3. 含 `SpriteSheet/.../Map/` 与 `SpriteSet/...` 的 bundle：按深层目录与关键字检索小地图贴图位置。

特点：
    - 复用 bundle_io.py 的 AddressableShield + 惰性读取器，跳过 `.resS`，全程只需几秒；
    - 无需安装 TypeTreeGeneratorAPI；
    - 输出精简可读的 UTF-8 报告 `map_schema_report.json`，直接用于编写第二步零猜测全量提取器。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    import bundle_io
except ImportError as exc:
    print(f"[ERROR] 未找到同目录下的 bundle_io.py: {exc}", file=sys.stderr)
    sys.exit(1)

# ========================== 配置区 ==========================
TARGET_DIR = r"E:\w11\mxd\mxdclassic\Maplestory_Classic_Data\StreamingAssets\aa\w"
REPORT_PATH = "map_schema_report.json"
MAP_SCAN_SAMPLE_LIMIT = 150  # 最多扫描多少张真实地图统计字段并集（越多越全，150张约 1~2 秒）
PREFERRED_MAP_IDS = ("100000000", "100010000", "101000000", "102000000", "103000000", "104000000")
# ============================================================

MAP_ID_RE = re.compile(r"(?:^|/)(\d{6,9})(?:\.img)?\.wzjson$", re.IGNORECASE)
SHEET_MAP_ID_RE = re.compile(r"(?:^|/)(\d{6,9})(?:\.img)?\.(?:asset|wzspritesheet|png)$", re.IGNORECASE)


def configure_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def import_unitypy():
    try:
        import UnityPy  # type: ignore
    except ImportError as exc:
        print(f"[ERROR] 未安装 UnityPy，请先执行: py -m pip install UnityPy cryptography Pillow\n{exc}", file=sys.stderr)
        sys.exit(1)
    return UnityPy


def norm_parts(cpath: str) -> List[str]:
    parts = [p for p in str(cpath).replace("\\", "/").strip("/").split("/") if p]
    if parts and parts[0].lower() == "assets":
        parts = parts[1:]
    return parts


def dir_prefix(cpath: str, depth: int) -> str:
    parts = norm_parts(cpath)
    dirs = parts[:-1] if len(parts) > 1 else parts
    return "/".join(dirs[:depth])


def deref_obj(item: Any) -> Any:
    deref = getattr(item, "deref", None)
    return deref() if callable(deref) else item


def compact_sample(val: Any, depth: int = 0, max_depth: int = 5, max_keys: int = 25) -> Any:
    if depth >= max_depth:
        if isinstance(val, dict):
            return f"<dict keys={len(val)}>"
        if isinstance(val, list):
            return f"<list len={len(val)}>"
        return val
    if val is None or isinstance(val, (bool, int, float)):
        return val
    if isinstance(val, str):
        return val if len(val) <= 120 else f"{val[:120]}...<len={len(val)}>"
    if isinstance(val, dict):
        items = list(val.items())
        out = {str(k): compact_sample(v, depth + 1, max_depth, max_keys) for k, v in items[:max_keys]}
        if len(items) > max_keys:
            out["_truncated"] = f"total_keys={len(items)}"
        return out
    if isinstance(val, list):
        out_list = [compact_sample(x, depth + 1, max_depth, max_keys) for x in val[:3]]
        if len(val) > 3:
            out_list.append(f"<... total_len={len(val)}>")
        return out_list
    return repr(val)


def record_dict_fields(d: Dict[str, Any], schema: Dict[str, Dict[str, Any]]) -> None:
    """累加记录一个字典中每个字段出现次数、值类型集合与首个非空示例值。"""
    for k, v in d.items():
        ks = str(k)
        slot = schema.setdefault(ks, {"count": 0, "types": set(), "example": None})
        slot["count"] += 1
        slot["types"].add(type(v).__name__)
        if slot["example"] is None and v not in (None, "", [], {}):
            slot["example"] = compact_sample(v, max_depth=3, max_keys=12)


def finalize_schema(schema: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {
        k: {
            "count": info["count"],
            "types": sorted(info["types"]),
            "example": info["example"],
        }
        for k, info in sorted(schema.items(), key=lambda kv: (-kv[1]["count"], kv[0]))
    }


def probe_map_json_bundle(UnityPy: Any, bundle_path: Path) -> Dict[str, Any]:
    """深度探测 Map `.wzjson` bundle：目录树、真实地图字段并集、完整地图示例。"""
    report: Dict[str, Any] = {"bundle": str(bundle_path)}
    env = None
    try:
        env = bundle_io.open_bundle_lazy(UnityPy, bundle_path, include_resources=False)
        cdict = bundle_io.get_container_dict(env)
        p4_counts: Counter = Counter()
        p5_counts: Counter = Counter()
        map_entries: List[Tuple[str, str, Any]] = []  # (map_id, cpath, ref)
        non_map_samples: Dict[str, List[str]] = defaultdict(list)

        for raw_c, ref in cdict.items():
            cpath = str(raw_c)
            p4 = dir_prefix(cpath, 4)
            p5 = dir_prefix(cpath, 5)
            p4_counts[p4] += 1
            p5_counts[p5] += 1

            m = MAP_ID_RE.search(cpath.replace("\\", "/"))
            if m and "/map/" in cpath.lower() and "/back/" not in cpath.lower() and "/obj/" not in cpath.lower() and "/tile/" not in cpath.lower():
                map_entries.append((m.group(1), cpath, ref))
            else:
                if len(non_map_samples[p4]) < 5:
                    non_map_samples[p4].append(cpath)

        report["total_container_entries"] = len(cdict)
        report["dir_depth4_counts"] = dict(p4_counts.most_common(40))
        report["dir_depth5_counts"] = dict(p5_counts.most_common(60))
        report["non_map_path_samples"] = dict(non_map_samples)
        report["numeric_map_count"] = len(map_entries)
        report["sample_numeric_map_paths"] = [c for _, c, _ in map_entries[:20]]

        # 挑选要扫描的地图样本：优先包含经典 ID + 均匀跨子目录抽样
        map_by_id = {mid: (mid, cpath, ref) for mid, cpath, ref in map_entries}
        chosen: List[Tuple[str, str, Any]] = []
        chosen_ids = set()
        for pid in PREFERRED_MAP_IDS:
            if pid in map_by_id:
                chosen.append(map_by_id[pid])
                chosen_ids.add(pid)

        if map_entries:
            step = max(1, len(map_entries) // max(1, MAP_SCAN_SAMPLE_LIMIT - len(chosen)))
            for item in map_entries[::step]:
                if item[0] not in chosen_ids:
                    chosen.append(item)
                    chosen_ids.add(item[0])
                    if len(chosen) >= MAP_SCAN_SAMPLE_LIMIT:
                        break

        top_keys_counts: Counter = Counter()
        info_schema: Dict[str, Dict[str, Any]] = {}
        minimap_schema: Dict[str, Dict[str, Any]] = {}
        foothold_leaf_schema: Dict[str, Dict[str, Any]] = {}
        ladder_schema: Dict[str, Dict[str, Any]] = {}
        portal_schema: Dict[str, Dict[str, Any]] = {}
        life_schema: Dict[str, Dict[str, Any]] = {}
        life_type_counts: Counter = Counter()
        foothold_nesting_samples: List[str] = []

        maps_with_minimap = 0
        maps_with_link = 0
        maps_with_foothold = 0
        maps_with_ladder = 0
        maps_with_portal = 0
        maps_with_life = 0
        link_examples: List[Dict[str, Any]] = []
        detailed_map_samples: List[Dict[str, Any]] = []
        decode_errors: List[str] = []

        for mid, cpath, ref in chosen:
            try:
                obj = deref_obj(ref)
                raw = obj.get_raw_data()
                decoded, ver = bundle_io.decode_wzjs_from_raw(raw)
                if not isinstance(decoded, dict):
                    decode_errors.append(f"{cpath}: decoded type is {type(decoded).__name__}")
                    continue
            except Exception as exc:
                decode_errors.append(f"{cpath}: {type(exc).__name__}: {exc}")
                continue

            for tk in decoded.keys():
                top_keys_counts[str(tk)] += 1

            # info
            info_node = decoded.get("info")
            if isinstance(info_node, dict):
                record_dict_fields(info_node, info_schema)
                if "link" in info_node:
                    maps_with_link += 1
                    if len(link_examples) < 5:
                        link_examples.append({"map_id": mid, "cpath": cpath, "info_link": info_node.get("link"), "top_keys": list(decoded.keys())})

            # miniMap（兼容大小写探测）
            mm_key = next((k for k in decoded.keys() if str(k).lower() == "minimap"), None)
            mm_node = decoded.get(mm_key) if mm_key else None
            if isinstance(mm_node, dict):
                maps_with_minimap += 1
                record_dict_fields(mm_node, minimap_schema)

            # foothold（检测层级深度：通常 foothold -> layer -> group -> fh_id -> {x1,y1,x2,y2,...}）
            fh_key = next((k for k in decoded.keys() if str(k).lower() == "foothold"), None)
            fh_node = decoded.get(fh_key) if fh_key else None
            if isinstance(fh_node, dict) and fh_node:
                maps_with_foothold += 1
                for l_k, l_v in fh_node.items():
                    if not isinstance(l_v, dict):
                        continue
                    for g_k, g_v in l_v.items():
                        if not isinstance(g_v, dict):
                            continue
                        if "x1" in g_v or "x2" in g_v:
                            # 2 层嵌套
                            if len(foothold_nesting_samples) < 3:
                                foothold_nesting_samples.append(f"{mid}: 2-level ({l_k} -> {g_k})")
                            record_dict_fields(g_v, foothold_leaf_schema)
                        else:
                            # 3 层嵌套
                            for f_k, f_v in g_v.items():
                                if isinstance(f_v, dict):
                                    if len(foothold_nesting_samples) < 3:
                                        foothold_nesting_samples.append(f"{mid}: 3-level ({l_k} -> {g_k} -> {f_k})")
                                    record_dict_fields(f_v, foothold_leaf_schema)

            # ladderRope
            lr_key = next((k for k in decoded.keys() if str(k).lower() in ("ladderrope", "ladder", "rope")), None)
            lr_node = decoded.get(lr_key) if lr_key else None
            if isinstance(lr_node, dict) and lr_node:
                maps_with_ladder += 1
                for v in lr_node.values():
                    if isinstance(v, dict):
                        record_dict_fields(v, ladder_schema)

            # portal
            pt_key = next((k for k in decoded.keys() if str(k).lower() == "portal"), None)
            pt_node = decoded.get(pt_key) if pt_key else None
            if isinstance(pt_node, dict) and pt_node:
                maps_with_portal += 1
                for v in pt_node.values():
                    if isinstance(v, dict):
                        record_dict_fields(v, portal_schema)

            # life
            lf_key = next((k for k in decoded.keys() if str(k).lower() == "life"), None)
            lf_node = decoded.get(lf_key) if lf_key else None
            if isinstance(lf_node, dict) and lf_node:
                maps_with_life += 1
                for v in lf_node.values():
                    if isinstance(v, dict):
                        record_dict_fields(v, life_schema)
                        if "type" in v:
                            life_type_counts[str(v["type"])] += 1

            # 保留 3 张最丰富的地图完整字段预览（含 miniMap + foothold + ladderRope + portal + life）
            is_rich = all([mm_node, fh_node, lr_node, pt_node, lf_node])
            if (is_rich and len(detailed_map_samples) < 3) or (mid in PREFERRED_MAP_IDS[:2] and len(detailed_map_samples) < 4):
                if not any(s["map_id"] == mid for s in detailed_map_samples):
                    sample_obj: Dict[str, Any] = {
                        "map_id": mid,
                        "container_path": cpath,
                        "wzjs_version": ver,
                        "top_level_keys": list(decoded.keys()),
                        "info": compact_sample(info_node, max_depth=4, max_keys=50),
                        "miniMap": compact_sample(mm_node, max_depth=4, max_keys=30),
                    }
                    if isinstance(fh_node, dict):
                        first_l = next(iter(fh_node.items()), None)
                        sample_obj["foothold_sample"] = compact_sample(dict([first_l]) if first_l else {}, max_depth=5, max_keys=3)
                    if isinstance(lr_node, dict):
                        sample_obj["ladderRope_sample"] = compact_sample(dict(list(lr_node.items())[:2]), max_depth=4, max_keys=10)
                    if isinstance(pt_node, dict):
                        sample_obj["portal_sample"] = compact_sample(dict(list(pt_node.items())[:3]), max_depth=4, max_keys=10)
                    if isinstance(lf_node, dict):
                        sample_obj["life_sample"] = compact_sample(dict(list(lf_node.items())[:4]), max_depth=4, max_keys=10)
                    detailed_map_samples.append(sample_obj)

        report["maps_scanned"] = len(chosen)
        report["coverage_stats"] = {
            "maps_with_miniMap": maps_with_minimap,
            "maps_with_link": maps_with_link,
            "maps_with_foothold": maps_with_foothold,
            "maps_with_ladderRope": maps_with_ladder,
            "maps_with_portal": maps_with_portal,
            "maps_with_life": maps_with_life,
        }
        report["top_level_key_counts"] = dict(top_keys_counts.most_common())
        report["schemas"] = {
            "info": finalize_schema(info_schema),
            "miniMap": finalize_schema(minimap_schema),
            "foothold_nesting": foothold_nesting_samples,
            "foothold_leaf": finalize_schema(foothold_leaf_schema),
            "ladderRope_item": finalize_schema(ladder_schema),
            "portal_item": finalize_schema(portal_schema),
            "life_item": finalize_schema(life_schema),
            "life_type_values": dict(life_type_counts),
        }
        report["link_examples"] = link_examples
        report["detailed_map_samples"] = detailed_map_samples
        if decode_errors:
            report["decode_errors"] = decode_errors[:15]
    finally:
        bundle_io.close_bundle_env(env)
    return report


def probe_string_bundle(UnityPy: Any, bundle_path: Path) -> Dict[str, Any]:
    """探测 String bundle 中所有名称表（重点展开 Map.json / Mob.json / Npc.json）。"""
    report: Dict[str, Any] = {"bundle": str(bundle_path)}
    env = None
    try:
        env = bundle_io.open_bundle_lazy(UnityPy, bundle_path, include_resources=False)
        cdict = bundle_io.get_container_dict(env)
        json_paths: List[Tuple[str, Any]] = []
        non_script_wzjs: List[str] = []

        for raw_c, ref in sorted(cdict.items(), key=lambda kv: str(kv[0]).lower()):
            cpath = str(raw_c)
            low = cpath.lower()
            if low.endswith(".json"):
                json_paths.append((cpath, ref))
            elif low.endswith(".wzjson") and "/scriptstring/" not in low:
                non_script_wzjs.append(cpath)

        report["json_text_asset_paths"] = [c for c, _ in json_paths]
        report["non_script_wzjson_paths"] = non_script_wzjs

        target_samples: Dict[str, Any] = {}
        for cpath, ref in json_paths:
            stem = Path(cpath).stem.lower()
            if stem in ("map", "mob", "npc", "fieldgroup", "timespawnmob", "string"):
                try:
                    obj = deref_obj(ref)
                    inst = obj.parse_as_object() if hasattr(obj, "parse_as_object") else obj.read()
                    script = getattr(inst, "m_Script", None) or getattr(inst, "script", None)
                    txt = script if isinstance(script, str) else bytes(script or b"").decode("utf-8-sig", errors="replace")
                    parsed = json.loads(txt)
                    target_samples[cpath] = {
                        "type": type(parsed).__name__,
                        "total_entries": len(parsed) if isinstance(parsed, (dict, list)) else None,
                        "sample": compact_sample(parsed, max_depth=4, max_keys=5),
                    }
                except Exception as exc:
                    target_samples[cpath] = {"error": f"{type(exc).__name__}: {exc}"}
        report["key_table_samples"] = target_samples
    finally:
        bundle_io.close_bundle_env(env)
    return report


def probe_minimap_visual_bundles(UnityPy: Any, bundle_paths: List[Path]) -> List[Dict[str, Any]]:
    """在 SpriteSheet / SpriteSet / Atlas 包中精确检索小地图贴图与路径命名规律。"""
    results: List[Dict[str, Any]] = []
    for bp in bundle_paths:
        env = None
        try:
            env = bundle_io.open_bundle_lazy(UnityPy, bp, include_resources=False)
            cdict = bundle_io.get_container_dict(env)
            p5_counts: Counter = Counter()
            p6_counts: Counter = Counter()
            minimap_paths: List[str] = []
            map_sheet_entries: List[Tuple[str, Any]] = []
            map_png_samples: List[str] = []

            for raw_c, ref in cdict.items():
                cpath = str(raw_c)
                low = cpath.lower()
                p5_counts[dir_prefix(cpath, 5)] += 1
                p6_counts[dir_prefix(cpath, 6)] += 1

                if "minimap" in low or "worldmap" in low:
                    if len(minimap_paths) < 40:
                        minimap_paths.append(cpath)

                if "/map/" in low and "/back/" not in low and "/obj/" not in low and "/tile/" not in low:
                    if low.endswith((".asset", ".wzspritesheet")):
                        map_sheet_entries.append((cpath, ref))
                    elif low.endswith(".png") and len(map_png_samples) < 25:
                        map_png_samples.append(cpath)

            entry_info: Dict[str, Any] = {
                "bundle": bp.name,
                "total_container": len(cdict),
                "dir_depth5_counts": dict(p5_counts.most_common(30)),
                "dir_depth6_counts": dict(p6_counts.most_common(40)),
                "minimap_or_worldmap_container_paths": minimap_paths,
                "non_back_obj_tile_map_sheets_count": len(map_sheet_entries),
                "non_back_obj_tile_map_sheets_samples": [c for c, _ in map_sheet_entries[:25]],
                "non_back_obj_tile_map_png_samples": map_png_samples,
            }

            # 解析最多 6 个地图相关 SpriteSheet，检查内部 sub-sprite 键名是否包含 miniMap/canvas
            parsed_sheets: List[Dict[str, Any]] = []
            # 优先挑含数字地图 ID 或 minimap 的 sheet
            prio_sheets = sorted(
                map_sheet_entries,
                key=lambda kv: (
                    0 if ("minimap" in kv[0].lower() or any(pid in kv[0] for pid in PREFERRED_MAP_IDS)) else
                    1 if SHEET_MAP_ID_RE.search(kv[0].replace("\\", "/")) else 2,
                    kv[0].lower(),
                ),
            )
            for cpath, ref in prio_sheets[:6]:
                s_rec: Dict[str, Any] = {"container_path": cpath}
                try:
                    obj = deref_obj(ref)
                    raw = obj.get_raw_data()
                    rects = bundle_io.parse_unity_spritesheet_asset(raw)
                    s_rec["entry_count"] = len(rects)
                    s_rec["sample_entries"] = {k: list(v) for k, v in list(rects.items())[:15]}
                    mm_hits = {
                        k: list(v)
                        for k, v in rects.items()
                        if any(h in k.lower() for h in ("minimap", "canvas"))
                    }
                    if mm_hits:
                        s_rec["minimap_hits_count"] = len(mm_hits)
                        s_rec["minimap_hits_sample"] = dict(list(mm_hits.items())[:15])
                except Exception as exc:
                    s_rec["error"] = f"{type(exc).__name__}: {exc}"
                parsed_sheets.append(s_rec)

            if parsed_sheets:
                entry_info["parsed_map_sheets"] = parsed_sheets

            # 仅收录与 Map / MiniMap 相关的视觉包，避免输出无关角色/怪物包
            if minimap_paths or map_sheet_entries or any("/map" in k.lower() for k in p5_counts):
                results.append(entry_info)
        except Exception as exc:
            results.append({"bundle": bp.name, "error": f"{type(exc).__name__}: {exc}"})
        finally:
            bundle_io.close_bundle_env(env)
    return results


def main() -> int:
    global MAP_SCAN_SAMPLE_LIMIT

    configure_console()
    parser = argparse.ArgumentParser(description="地图 WZJS / String 表 / 小地图贴图专项结构探测")
    parser.add_argument("--path", default=TARGET_DIR, help="StreamingAssets/aa/w 目录路径")
    parser.add_argument("--report", default=REPORT_PATH, help="输出 UTF-8 JSON 报告路径")
    parser.add_argument("--max-maps", type=int, default=MAP_SCAN_SAMPLE_LIMIT, help="抽样扫描地图数量")
    args = parser.parse_args()

    MAP_SCAN_SAMPLE_LIMIT = max(10, args.max_maps)

    UnityPy = import_unitypy()
    base = Path(args.path).expanduser()
    if not base.is_dir():
        print(f"[ERROR] 目录不存在: {base}", file=sys.stderr)
        return 2

    all_bundles = sorted(base.rglob("*.bundle"))
    print(f"[INFO] 发现 {len(all_bundles)} 个 .bundle，开始定位 Map JSON / String / Map SpriteSheet 包...")

    map_json_bundles: List[Path] = []
    string_bundles: List[Path] = []
    visual_bundles: List[Path] = []

    for bp in all_bundles:
        low = bp.name.lower()
        if low.startswith(("spritesheet_", "spriteset_", "atlas_", "local_")):
            visual_bundles.append(bp)
            continue
        if not low.startswith("json_"):
            continue
        # 快速判断该 json_*.bundle 属于 Map 还是 String
        env = None
        try:
            env = bundle_io.open_bundle_lazy(UnityPy, bp, include_resources=False)
            cdict = bundle_io.get_container_dict(env)
            sample_keys = [str(k).lower() for k in list(cdict.keys())[:20]]
            if any("wzassets/json/map/" in k for k in sample_keys):
                map_json_bundles.append(bp)
            elif any("wzassets/json/string/" in k for k in sample_keys):
                string_bundles.append(bp)
        except Exception as exc:
            print(f"[WARN] 跳过预检失败的包 {bp.name}: {type(exc).__name__}: {exc}")
        finally:
            bundle_io.close_bundle_env(env)

    print(f"[INFO] 定位结果: Map JSON 包={len(map_json_bundles)}, String 包={len(string_bundles)}, 视觉包={len(visual_bundles)}")

    map_reports = []
    for bp in map_json_bundles:
        print(f"[INFO] 正在深度扫描地图包: {bp.name} ...")
        mr = probe_map_json_bundle(UnityPy, bp)
        map_reports.append(mr)
        print(
            f"  -> 数值地图数: {mr.get('numeric_map_count')} | 抽样扫描: {mr.get('maps_scanned')} | "
            f"覆盖统计: {mr.get('coverage_stats')}"
        )
        print(f"  -> 顶层键分布: {mr.get('top_level_key_counts')}")
        print(f"  -> miniMap 字段: {list((mr.get('schemas') or {}).get('miniMap', {}).keys())}")
        print(f"  -> info 字段: {list((mr.get('schemas') or {}).get('info', {}).keys())}")
        print(f"  -> foothold 叶子字段: {list((mr.get('schemas') or {}).get('foothold_leaf', {}).keys())}")
        print(f"  -> ladderRope 字段: {list((mr.get('schemas') or {}).get('ladderRope_item', {}).keys())}")
        print(f"  -> portal 字段: {list((mr.get('schemas') or {}).get('portal_item', {}).keys())}")
        print(f"  -> life 字段: {list((mr.get('schemas') or {}).get('life_item', {}).keys())} (types={((mr.get('schemas') or {}).get('life_type_values'))})")

    string_reports = []
    for bp in string_bundles:
        print(f"[INFO] 正在扫描字符串包: {bp.name} ...")
        sr = probe_string_bundle(UnityPy, bp)
        string_reports.append(sr)
        print(f"  -> JSON 表数: {len(sr.get('json_text_asset_paths', []))} | 重点展开: {list((sr.get('key_table_samples') or {}).keys())}")

    print(f"[INFO] 正在检索视觉包中的小地图贴图位置...")
    visual_reports = probe_minimap_visual_bundles(UnityPy, visual_bundles)
    for vr in visual_reports:
        print(
            f"  -> {vr.get('bundle')}: minimap_paths={len(vr.get('minimap_or_worldmap_container_paths', []))}, "
            f"non_back_map_sheets={vr.get('non_back_obj_tile_map_sheets_count', 0)}"
        )

    out_path = Path(args.report)
    payload = {
        "target_dir": str(base),
        "map_json_reports": map_reports,
        "string_reports": string_reports,
        "minimap_visual_reports": visual_reports,
    }
    with out_path.open("w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print(f"\n[DONE] 地图专项探测报告已保存: {out_path.resolve()}")
    print("       请将该文件上传给我，我将据此编写 100% 精准的正式全量地图提取脚本！")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
