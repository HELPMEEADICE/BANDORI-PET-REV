"""Build Re LIVE! packs from extracted_live2d_all and the offline Karthuria catalog."""
import argparse
import io
import json
import shutil
import tarfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path

import zstandard
from opencc import OpenCC

BANDORI = dict(zip("805 806 807 808 809 826 827 828 830 831".split(),
                   "kasumi tae rimi saaya arisa pareo chu2 lock rei masuki".split()))
SCHOOLS = ["圣翔音乐学园", "凛明馆女学校", "芙洛提亚艺术学校", "西克菲尔特音乐学院",
           "西克菲尔特音乐学院中等部", "青岚综合艺术院"]
SCHOOL_IDS = {str(cid): index for index, ids in enumerate((
    range(101, 110), range(201, 206), range(301, 306), range(401, 406),
    range(406, 411), range(501, 504),
)) for cid in ids}
ALIASES = {"音无一爱": "音无一惠", "凤未知留": "凤满", "野野宫菈乐菲": "野野宫拉拉芬"}
INDEX = ".bandori_zst_index.json"


def crossover_label(cid, mid):
    if cid > "809":
        return "RAS 舞台装"
    return "花咲川制服" if mid.endswith("2") else "波点舞台装"


def pack(job):
    target, files = job
    tmp = target.with_suffix(".tmp")
    with ExitStack() as stack:
        old = None
        keep = []
        if target.parent.name == "models":
            stream = stack.enter_context(zstandard.ZstdDecompressor().stream_reader(
                stack.enter_context(target.open("rb"))))
            old = stack.enter_context(tarfile.open(fileobj=stream, mode="r|"))
            first = old.next()
            if first.name != INDEX:
                raise ValueError(target)
            keep = [n for n in json.load(old.extractfile(first))["files"] if n not in files]
        output = stack.enter_context(zstandard.ZstdCompressor(level=4).stream_writer(
            stack.enter_context(tmp.open("wb"))))
        tar = stack.enter_context(tarfile.open(fileobj=output, mode="w|"))
        data = json.dumps({"files": keep + list(files)}).encode()
        info = tarfile.TarInfo(INDEX)
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
        if old:
            remaining = set(keep)
            for member in old:
                if member.name in remaining:
                    tar.addfile(member, old.extractfile(member))
                    remaining.remove(member.name)
            if remaining:
                raise ValueError(remaining)
        for name, path in files.items():
            tar.add(path, name, recursive=False)
    tmp.replace(target)
    print(target, flush=True)


def save(path, data):
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf8")


def main(source, profiles):
    root = Path("revue_starlight_models")
    root.mkdir(exist_ok=True)
    dest = Path("revue_starlight_characters")
    dest.mkdir(exist_ok=True)
    profile_dirs = {p.parent.name: p.parent for p in profiles.glob("*/*/soul.md")}
    for name in ("README.md", "LICENSE"):
        shutil.copy2(profiles / name, dest)
    site = source / "web_karthuria/dist"
    characters = json.loads((site / "characters.json").read_bytes())
    models = {m["id"]: m for m in json.loads((site / "models.json").read_bytes())}
    for i in range(1, 6):
        shutil.copy2(site / f"icons/icon_school_badge_{i}.png", Path("band_logo") / f"revue_school_{i}.png")
    # Preserve curated labels for costumes without a title in the game data.
    existing = Path("revue_starlight_outfit.json")
    previous = json.loads(existing.read_bytes())["characters"] if existing.exists() else {}
    outfits = {}
    bands = defaultdict(list)
    packs = defaultdict(dict)
    bg = json.loads(Path("outfit.json").read_bytes())
    converter = OpenCC("t2s")
    for folder in sorted((source / "extracted_live2d_all").iterdir()):
        if not folder.is_dir():
            continue
        mid = folder.name.split("_")[0]
        cid = mid[:3]
        name, _, title = models[mid]["name"].partition(" · ")
        # Story sprites and playable cards can refer to the same actor.
        if "601" <= cid <= "605":
            cid = str(int(cid) - 195)
        if cid not in SCHOOL_IDS and cid not in BANDORI:
            continue
        label = converter.convert(title).replace(name, "").strip()
        if cid in BANDORI:
            key = BANDORI[cid]
            target = Path("models") / f"{key}.zst"
            costume = "relive_" + mid
            bg["characters"][key]["costumes"][costume] = "Re LIVE! · " + crossover_label(cid, mid)
        else:
            key = "rs_" + cid
            stem = characters[cid]["first_name"]["en"].lower().replace(" ", "")
            if not stem.isascii() or not stem.isalpha() or (key not in outfits and root / f"{stem}.zst" in packs):
                raise ValueError(f"Invalid or duplicate character name: {stem}")
            target = root / f"{stem}.zst"
            costume = mid
            school = SCHOOL_IDS[cid]
            if key not in outfits:
                display = ALIASES.get(name, name)
                shutil.copytree(profile_dirs[display], dest / display, dirs_exist_ok=True)
                shutil.copy2(site / f"icons/chara_portrait_{cid}.png", dest / display / "portrait.png")
                bands[school].append(key)
                outfits[key] = {"display": display, "costumes": {}}
            costumes = outfits[key]["costumes"]
            if not label or label == mid:
                label = previous.get(key, {}).get("costumes", {}).get(mid, f"造型 {mid}")
            if label in costumes.values():
                label += f" · {mid}"
            costumes[mid] = label
            icon = site / f"icons/card_icon_{mid}.png"
            if icon.exists():
                packs[target].setdefault("character.png", icon)
        for path in sorted(folder.rglob("*")):
            if path.is_file():
                packs[target][costume + "/" + path.relative_to(folder).as_posix()] = path
    save("outfit.json", bg)
    save("revue_starlight_outfit.json", {"characters": outfits})
    save("revue_starlight_band.json", {"bands": [
        {"id": f"rs_school_{i}", "display": SCHOOLS[i], "characters": sorted(keys),
         "logo": f"band_logo/revue_school_{(1, 2, 3, 4, 4, 5)[i]}.png"}
        for i, keys in sorted(bands.items())]})
    with ThreadPoolExecutor(5) as pool:
        list(pool.map(pack, packs.items()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("profiles", type=Path)
    main(**vars(parser.parse_args()))
