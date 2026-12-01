# -*- coding: utf-8 -*-
"""生成 reprocessing.json:全部可化矿物品(装备 / 弹药 / 常用物品 / 舰船 等)的化矿数据。

材料数量来自官方 SDE 的 typeMaterials.jsonl,物品/材料中文名与分组优先取网易 ESI,
缺失时回退到 SDE 中文名。输出文件供 Web 页面与 update_market.py 读取,运行期不再需要 SDE。

收录范围:已发布、有 typeMaterials 的物品,且大类属于「能丢进化矿机的东西」
(装备、弹药、舰船、常用物品、无人机、建筑装备、可部署物品、子系统、铁骑舰载机)。
排除植入体、矿石、行星工业、服饰、蓝图等不可化矿或不属于「垃圾」的大类。

用法:
    python build_reprocessing_data.py
    python build_reprocessing_data.py --sde /path/to/sde.zip
    python build_reprocessing_data.py --sde /path/to/sde.zip --no-esi
"""
import argparse
import json
import os
import tempfile
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

ESI = "https://ali-esi.evepc.163.com/latest"
DATASOURCE = "serenity"
SDE_URL = "https://developers.eveonline.com/static-data/eve-online-static-data-latest-jsonl.zip"
HEADERS = {"User-Agent": "eve-cost/0.9 (https://github.com/Deepsealeviathan/Eve-cost)"}
MAX_WORKERS = 8
MAX_RETRIES = 4
PROGRESS_EVERY = 500

BASE_DIR = Path(__file__).resolve().parent
OUTPUT = BASE_DIR / "reprocessing.json"

# SDE 大类 ID(见 categories.jsonl)。只要这些:可以进回收站的东西。
RECYCLABLE_CATEGORIES = {
    6: "舰船",
    7: "装备",
    8: "弹药",
    17: "常用物品",
    18: "无人机",
    22: "可部署物品",
    32: "子系统",
    66: "建筑装备",
    87: "铁骑舰载机",
}


def esi_get(path):
    """带重试的 ESI GET;404 返回 None。"""
    url = f"{ESI}{path}"
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = requests.get(url, params={"datasource": DATASOURCE, "language": "zh"},
                                headers=HEADERS, timeout=30)
            if resp.status_code == 404:
                return None
            if resp.status_code in (420, 429, 500, 502, 503, 504):
                raise requests.RequestException(f"HTTP {resp.status_code}")
            resp.raise_for_status()
            return resp.json()
        except (requests.RequestException, ValueError) as e:
            if attempt == MAX_RETRIES:
                print(f"[失败] {path}: {e}")
                return None
            time.sleep(2 * attempt)
    return None


def download_sde():
    fd, path = tempfile.mkstemp(prefix="eve-sde-", suffix=".zip")
    os.close(fd)
    print(f"下载 SDE: {SDE_URL}")
    with requests.get(SDE_URL, headers=HEADERS, timeout=300, stream=True) as resp:
        resp.raise_for_status()
        with open(path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=1024 * 1024):
                f.write(chunk)
    return path


def read_jsonl(zf, name):
    with zf.open(name) as f:
        for line in f:
            yield json.loads(line)


def zh_name(value):
    """SDE 名称字段是多语言 dict;取中文,缺失时取英文。"""
    if isinstance(value, dict):
        return value.get("zh") or value.get("en") or ""
    return value or ""


def collect_candidates(zip_path):
    """按大类、是否发布、是否有化矿材料筛出候选物品,并带出材料的 SDE 中文名。"""
    with zipfile.ZipFile(zip_path) as zf:
        groups = {row["_key"]: row for row in read_jsonl(zf, "groups.jsonl")}
        materials = {
            row["_key"]: row.get("materials") or []
            for row in read_jsonl(zf, "typeMaterials.jsonl")
        }
        candidates = {}
        for row in read_jsonl(zf, "types.jsonl"):
            group = groups.get(row.get("groupID"))
            if not group or not row.get("published"):
                continue
            category_id = group.get("categoryID")
            if category_id not in RECYCLABLE_CATEGORIES:
                continue
            if not materials.get(row["_key"]):
                continue
            candidates[row["_key"]] = {
                "kind": RECYCLABLE_CATEGORIES[category_id],
                "category_id": category_id,
                "meta_level": row.get("metaLevel") or 0,
                "group_id": row.get("groupID"),
                "portion_size": row.get("portionSize") or 1,
                "sde_name": zh_name(row.get("name")),
                "sde_group": zh_name(group.get("name")),
                "materials": materials[row["_key"]],
            }

        # 材料 id 的 SDE 中文名,作为 ESI 名称的回退
        material_ids = {m["materialTypeID"] for info in candidates.values()
                        for m in info["materials"]}
        sde_material_names = {}
        for row in read_jsonl(zf, "types.jsonl"):
            if row["_key"] in material_ids:
                sde_material_names[row["_key"]] = zh_name(row.get("name"))
    return candidates, sde_material_names


def resolve_esi(candidates, sde_material_names, use_esi=True):
    """批量取网易 ESI 的物品名、分组名与材料名,尽可能使用晨曦本地化文本。"""
    type_ids = set(candidates)
    for info in candidates.values():
        type_ids.update(m["materialTypeID"] for m in info["materials"])
    group_ids = {info["group_id"] for info in candidates.values()}

    type_data = {}
    group_data = {}
    if use_esi:
        def fetch_type(type_id):
            return type_id, esi_get(f"/universe/types/{type_id}")

        def fetch_group(group_id):
            return group_id, esi_get(f"/universe/groups/{group_id}")

        print(f"查询晨曦物品信息:{len(type_ids)} 个 type、{len(group_ids)} 个分组...")
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            for i, (type_id, data) in enumerate(pool.map(fetch_type, sorted(type_ids)), 1):
                if data:
                    type_data[type_id] = data
                if i % PROGRESS_EVERY == 0:
                    print(f"  物品 {i}/{len(type_ids)}")
            for group_id, data in pool.map(fetch_group, sorted(group_ids)):
                if data:
                    group_data[group_id] = data

        missing = sorted(set(candidates) - set(type_data))
        print(f"ESI 物品信息: {len(candidates) - len(missing)}/{len(candidates)} 个可用")
        if missing:
            print(f"晨曦不存在/未发布而跳过 {len(missing)} 个: {missing[:10]}...")
    else:
        print("跳过 ESI 查询,使用 SDE 中文名(--no-esi)")

    material_names = dict(sde_material_names)
    items = []
    for type_id, info in candidates.items():
        esi_type = type_data.get(type_id)
        if use_esi and not esi_type:
            continue
        group = group_data.get(info["group_id"])
        materials = []
        for mat in info["materials"]:
            mat_id = mat["materialTypeID"]
            mat_type = type_data.get(mat_id)
            if mat_type and mat_type.get("name"):
                material_names[mat_id] = mat_type["name"]
            materials.append({"id": mat_id, "quantity": mat["quantity"]})
        items.append({
            "id": type_id,
            "name": (esi_type or {}).get("name") or info["sde_name"],
            "group": (group or {}).get("name") or info["sde_group"],
            "kind": info["kind"],
            "meta_level": info["meta_level"],
            "portion_size": (esi_type or {}).get("portion_size") or info["portion_size"],
            "materials": materials,
        })

    items.sort(key=lambda x: (x["kind"], x["group"], x["name"]))
    return items, material_names


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--sde", help="已下载的 SDE jsonl zip;省略则自动下载最新版")
    parser.add_argument("--output", default=str(OUTPUT))
    parser.add_argument("--no-esi", action="store_true", help="不查晨曦 ESI,直接用 SDE 中文名")
    args = parser.parse_args()

    sde_path = args.sde
    temporary = False
    if not sde_path:
        sde_path = download_sde()
        temporary = True
    try:
        candidates, sde_material_names = collect_candidates(sde_path)
        print(f"SDE 候选:{len(candidates)} 个")
        items, material_names = resolve_esi(candidates, sde_material_names,
                                            use_esi=not args.no_esi)
    finally:
        if temporary:
            os.unlink(sde_path)

    payload = {
        "version": 2,
        "max_rate": 0.55,
        "material_names": {str(k): v for k, v in material_names.items()},
        "items": items,
    }
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    print(f"已写入 {args.output}:{len(items)} 个物品,{len(material_names)} 种化矿产物")


if __name__ == "__main__":
    main()
