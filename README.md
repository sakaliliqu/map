# Unity `.bundle` 地图数据全量提取工具

基于 `UnityPy` 的地图数据全量提取工具集，自动兼容普通 UnityFS 与 GUPS AddressableShield (`0x29EFACA4`) 封装，以及 `WZJS` v5/v6 二进制节点树与 `SpriteSheet` 图集裁切。

## 文件说明

| 文件 | 用途 |
|---|---|
| `run_gui.bat` | **Windows 一键双击启动器**：自动检测 Python 与依赖并打开图形界面 |
| `map_extractor_gui.py` | **图形界面版地图提取工具**：可视化选择 `.bundle` 目录/输出目录、搜索挑选地图、实时进度条与日志 |
| `extract_maps.py` | **命令行版全量地图提取脚本**：导出每张地图为独立 UTF-8 JSON，可选导出小地图 PNG 与总索引 `maps_index.json` |
| `bundle_io.py` | 共享底层模块：AddressableShield 流式解封装、惰性 UnityFS 读取器、`WZJS` v5/v6 解码器、`SpriteSheet` 解析器 |
| `probe_map_schema.py` | 地图专项结构探测脚本（统计 Map WZJS 字段并集、String 表与小地图图集位置） |
| `probe_bundle.py` | 通用 Unity `.bundle` 资源结构探测脚本 |
| `requirements.txt` | Python 依赖清单 |

## 快速开始（图形界面，推荐）

直接双击 **`run_gui.bat`** 即可（会自动查找 `py`/`python` 并补装缺失依赖），或在终端运行：

```bat
py map_extractor_gui.py
```

在界面中点击 **「选择目录...」** 选中你的 `.bundle` 目录（选游戏根目录或 `StreamingAssets\aa\w` 均可自动识别），按需勾选小地图 PNG / `link` 继承 / 中文名关联，点 **「开始导出」** 或 **「扫描并挑选地图...」** 即可。

## 安装依赖（命令行模式）

```bat
py -m pip install -r requirements.txt
```

## 运行全量提取（`extract_maps.py`）

### 1. 先抽几张典型地图快速试跑（含小地图 PNG）
```bat
py -u extract_maps.py --bundle-dir E:\w11\mxd\mxdclassic\Maplestory_Classic_Data\StreamingAssets\aa\w --map-ids 100000000,100010000,101000000
```

### 2. 全量批量导出全部 3,850 张地图（含小地图 PNG 与 `maps_index.json`）
```bat
py -u extract_maps.py --bundle-dir E:\w11\mxd\mxdclassic\Maplestory_Classic_Data\StreamingAssets\aa\w
```

### 常用参数
- `--output-dir ./output/maps`：指定地图 JSON 输出目录
- `--minimap-dir ./output/minimaps`：指定小地图 PNG 输出目录
- `--map-ids 100000000,100010000`：仅导出指定地图 ID（自动补全 9 位前导零）
- `--no-png`：跳过小地图 PNG 导出（仅导出 JSON，速度更快）
- `--no-resolve-link`：不沿 `info.link` 继承目标地图地形/小地图
- `--no-names`：不关联中文地图/怪物/NPC 名称表
- `--compact`：输出紧凑单行 JSON（减小批量导出磁盘占用）
- 也可直接修改 `extract_maps.py` 顶部配置区后执行 `py -u extract_maps.py`

## 导出 JSON 结构概览

每张地图输出为 `<output_dir>/<9位地图ID>.json`（UTF-8，`ensure_ascii=False`）：
- `names`：来自 `String/CN/Map.json` 的 `streetName`、`mapName`、`mapDesc` 等
- `link`：`info.link` 原始引用、解析链、实际地形源地图 ID 及继承的段落列表
- `bounds`：`VRLeft/VRRight/VRTop/VRBottom`、`MR*`、`minimap_world_bounds` 及 `foothold_bounds`
- `info`：完整保留原始 `info` 所有字段与数值类型（`bgm`、`town`、`fieldLimit`、`mobRate`、`fs`、`swim`、`fly`、`link` 等）
- `miniMap`：`width`、`height`、`centerX`、`centerY`、`mag`、`scale (=2^mag)`、`canvas_rect`、`png_file`
- `foothold`：扁平平台列表，保留 `id`/`layer`/`group`、`x1/y1/x2/y2`、`prev/next`、`piece`、`forbidFallDown` 等全部物理属性，**完整保留竖直墙体（`is_wall=true`）**
- `ladderRope`：`id`、`x/y1/y2`、`l`/`kind`（`ladder`/`rope`）、`uf`、`page`、`piece` 等
- `portal`：`id`、`pn`、`pt`/`pt_name`、`x/y`、`tm`/`tn`/`tm_name`、`script` 及全部扩展属性
- `life`：按 `type` 分为 `mobs`（`"m"`）、`npcs`（`"n"`）、`other`，完整保留 `x/y/cy/fh/rx0/rx1/mobTime/f/hide/id` 并关联 `Mob.json`/`Npc.json` 中文名
- `extra`：通用递归保留所有其余顶层节点（`0`~`7`、`back`、`reactor`、`ToolTip`、`seat`、`noSkill`、`user`、`rectInfo` 及任何未知字段），零丢弃
