from __future__ import annotations

import contextlib
import io
import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from functools import wraps
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from .config import DATA_DIR
from .lang import tr
from .storage import atomic_write_json, is_there

logger = logging.getLogger("watchbot.rig")

RIGS_DIR = DATA_DIR / "rigs"
MAX_WATCH_CANVAS = 1024

VALID_ROLES = {
    "bg",
    "back_hair",
    "body",
    "body_acc",
    "neck",
    "ear_left",
    "ear_right",
    "head",
    "face",
    "nose",
    "blush",
    "eyewhite",
    "iris",
    "eyelash",
    "eye_left",
    "eye_right",
    "eyebrow",
    "mouth",
    "side_hair",
    "front_hair",
    "head_acc",
    "dangling_acc",
    "accessory",
    "custom",
}

# Roles that follow the rigid head bone (shared head pivot) vs torso bone
HEAD_ROLES = {
    "back_hair",
    "ear_left",
    "ear_right",
    "head",
    "face",
    "nose",
    "blush",
    "eyewhite",
    "iris",
    "eyelash",
    "eye_left",
    "eye_right",
    "eyebrow",
    "mouth",
    "side_hair",
    "front_hair",
    "head_acc",
    "dangling_acc",
    "accessory",
}

# Tuned 2.5D parameters per semantic role (hierarchical shared-pivot rigging — subtle & cohesive!)
ROLE_DEFAULTS: dict[str, dict[str, Any]] = {
    "bg":           {"group": "bg",   "parallax_x": -0.005, "parallax_y": -0.004, "sway": 0.00, "breath": 0.00, "blink_scale": 0.0,  "mouth_open": 0.0},
    "back_hair":    {"group": "head", "parallax_x": -0.008, "parallax_y": -0.005, "sway": 0.70, "breath": 0.55, "blink_scale": 0.0,  "mouth_open": 0.0},
    "body":         {"group": "body", "parallax_x": -0.004, "parallax_y": -0.002, "sway": 0.00, "breath": 0.65, "blink_scale": 0.0,  "mouth_open": 0.0},
    "body_acc":     {"group": "body", "parallax_x": -0.003, "parallax_y": -0.002, "sway": 0.25, "breath": 0.65, "blink_scale": 0.0,  "mouth_open": 0.0},
    "neck":         {"group": "body", "parallax_x": -0.001, "parallax_y": -0.001, "sway": 0.00, "breath": 0.50, "blink_scale": 0.0,  "mouth_open": 0.0},
    "ear_left":     {"group": "head", "parallax_x":  0.002, "parallax_y":  0.002, "sway": 0.65, "breath": 0.55, "blink_scale": 0.0,  "mouth_open": 0.0},
    "ear_right":    {"group": "head", "parallax_x":  0.002, "parallax_y":  0.002, "sway": 0.65, "breath": 0.55, "blink_scale": 0.0,  "mouth_open": 0.0},
    "head":         {"group": "head", "parallax_x":  0.002, "parallax_y":  0.002, "sway": 0.00, "breath": 0.55, "blink_scale": 0.0,  "mouth_open": 0.0},
    "face":         {"group": "head", "parallax_x":  0.002, "parallax_y":  0.002, "sway": 0.00, "breath": 0.55, "blink_scale": 0.0,  "mouth_open": 0.0},
    "nose":         {"group": "head", "parallax_x":  0.008, "parallax_y":  0.005, "sway": 0.00, "breath": 0.55, "blink_scale": 0.0,  "mouth_open": 0.0},
    "blush":        {"group": "head", "parallax_x":  0.006, "parallax_y":  0.004, "sway": 0.00, "breath": 0.55, "blink_scale": 0.0,  "mouth_open": 0.0},
    "eyewhite":     {"group": "head", "parallax_x":  0.007, "parallax_y":  0.005, "sway": 0.00, "breath": 0.55, "blink_scale": 1.0,  "mouth_open": 0.0},
    "iris":         {"group": "head", "parallax_x":  0.007, "parallax_y":  0.005, "sway": 0.00, "breath": 0.55, "blink_scale": 1.0,  "mouth_open": 0.0},
    "eyelash":      {"group": "head", "parallax_x":  0.007, "parallax_y":  0.005, "sway": 0.00, "breath": 0.55, "blink_scale": 0.85, "mouth_open": 0.0},
    "eye_left":     {"group": "head", "parallax_x":  0.007, "parallax_y":  0.005, "sway": 0.00, "breath": 0.55, "blink_scale": 1.0,  "mouth_open": 0.0},
    "eye_right":    {"group": "head", "parallax_x":  0.007, "parallax_y":  0.005, "sway": 0.00, "breath": 0.55, "blink_scale": 1.0,  "mouth_open": 0.0},
    "eyebrow":      {"group": "head", "parallax_x":  0.008, "parallax_y":  0.006, "sway": 0.00, "breath": 0.55, "blink_scale": 0.15, "mouth_open": 0.0},
    "mouth":        {"group": "head", "parallax_x":  0.007, "parallax_y":  0.005, "sway": 0.00, "breath": 0.55, "blink_scale": 0.0,  "mouth_open": 1.0},
    "side_hair":    {"group": "head", "parallax_x":  0.008, "parallax_y":  0.005, "sway": 0.55, "breath": 0.55, "blink_scale": 0.0,  "mouth_open": 0.0},
    "front_hair":   {"group": "head", "parallax_x":  0.010, "parallax_y":  0.006, "sway": 0.40, "breath": 0.55, "blink_scale": 0.0,  "mouth_open": 0.0},
    "head_acc":     {"group": "head", "parallax_x":  0.009, "parallax_y":  0.006, "sway": 0.10, "breath": 0.55, "blink_scale": 0.0,  "mouth_open": 0.0},
    "dangling_acc": {"group": "head", "parallax_x":  0.006, "parallax_y":  0.004, "sway": 0.55, "breath": 0.55, "blink_scale": 0.0,  "mouth_open": 0.0},
    "accessory":    {"group": "head", "parallax_x":  0.008, "parallax_y":  0.005, "sway": 0.20, "breath": 0.55, "blink_scale": 0.0,  "mouth_open": 0.0},
    "custom":       {"group": "body", "parallax_x":  0.002, "parallax_y":  0.002, "sway": 0.00, "breath": 0.50, "blink_scale": 0.0,  "mouth_open": 0.0},
}


def classify_layer_role(name: str, cx_norm: float = 0.5) -> str:
    """Classify See-through / Photoshop / CN / JP / EN layer names into exact 2.5D rig roles."""
    n = re.sub(r"[\s\-]+", "_", name.lower().strip())
    # Strip optional numeric prefix like "00_" or "14_"
    n_clean = re.sub(r"^\d+_", "", n)

    # 1. Exact See-through canonical layer names first (prevents substring traps like "topwear" matching "ear"!)
    seethrough_exact = {
        "back_hair": "back_hair",
        "front_hair": "front_hair",
        "side_hair": "side_hair",
        "topwear": "body",
        "bottomwear": "body",
        "outerwear": "body",
        "legwear": "body",
        "handwear": "body",
        "footwear": "body",
        "underwear": "body",
        "body": "body",
        "skin": "body",
        "neck": "neck",
        "neckwear": "body_acc",
        "face": "face",
        "head": "head",
        "nose": "nose",
        "mouth": "mouth",
        "eyebrow": "eyebrow",
        "eyebrows": "eyebrow",
        "eyewhite": "eyewhite",
        "eyewhites": "eyewhite",
        "sclera": "eyewhite",
        "irides": "iris",
        "iris": "iris",
        "pupil": "iris",
        "pupils": "iris",
        "eyelash": "eyelash",
        "eyelashes": "eyelash",
        "headwear": "head_acc",
        "eyewear": "head_acc",
        "earwear": "dangling_acc",
        "ears": "ear_left" if cx_norm < 0.5 else "ear_right",
        "tail": "body_acc",
        "wing": "body_acc",
        "wings": "body_acc",
        "background": "bg",
        "bg": "bg",
    }
    if n_clean in seethrough_exact:
        return seethrough_exact[n_clean]

    # 2. Compound clothing/wear checks BEFORE ear checks!
    if any(k in n_clean for k in (
        "topwear", "bottomwear", "outerwear", "legwear", "handwear", "footwear", "underwear",
        "cloth", "dress", "shirt", "outfit", "torso", "coat", "skirt", "sleeve", "glove", "shoe", "sock",
        "衣", "服", "裙", "身", "胸", "肩", "腕", "手", "腿", "鞋",
    )):
        return "body"
    if any(k in n_clean for k in ("headwear", "hat", "beret", "crown", "hairpin", "hair_acc", "eyewear", "glasses", "帽", "眼鏡", "髮飾", "发饰")):
        return "head_acc"
    if any(k in n_clean for k in ("earwear", "earring", "pendant", "tassel", "耳環", "耳环", "耳墜", "耳坠", "流蘇")):
        return "dangling_acc"
    if any(k in n_clean for k in ("neckwear", "collar", "choker", "scarf", "cape", "tail", "wing", "尾", "翼", "圍巾", "領結")):
        return "body_acc"

    # 3. Hair
    if any(k in n_clean for k in ("back_hair", "backhair", "hair_back", "後髮", "后发", "後ろ髪", "twin", "ponytail", "馬尾", "马尾")):
        return "back_hair"
    if any(k in n_clean for k in ("side_hair", "sidehair", "hair_side", "側髮", "侧发", "横髪", "鬢")):
        return "side_hair"
    if any(k in n_clean for k in ("front_hair", "fronthair", "bang", "hair_front", "瀏海", "刘海", "前髪", "ahoge", "呆毛")):
        return "front_hair"
    if any(k in n_clean for k in ("hair", "髮", "发", "髪")):
        return "front_hair"

    # 4. Facial features
    if any(k in n_clean for k in ("eyebrow", "brow", "眉")):
        return "eyebrow"
    if any(k in n_clean for k in ("eyewhite", "sclera", "眼白")):
        return "eyewhite"
    if any(k in n_clean for k in ("irides", "iris", "pupil", "瞳", "虹膜", "眼珠")):
        return "iris"
    if any(k in n_clean for k in ("eyelash", "lash", "eyelid", "睫", "眼皮")):
        return "eyelash"
    if any(k in n_clean for k in ("eye", "眼", "目")):
        if any(k in n_clean for k in ("_r", "right", "右")):
            return "eye_right"
        if any(k in n_clean for k in ("_l", "left", "左")):
            return "eye_left"
        return "eye_left" if cx_norm < 0.5 else "eye_right"
    if any(k in n_clean for k in ("nose", "鼻")):
        return "nose"
    if any(k in n_clean for k in ("mouth", "lip", "嘴", "口", "舌")):
        return "mouth"
    if any(k in n_clean for k in ("blush", "cheek", "腮紅", "腮红", "紅暈", "照れ", "チーク")):
        return "blush"

    # 5. Ears (strict word boundary so "wear" NEVER matches!)
    if (
        any(k in n_clean for k in ("cat_ear", "animal_ear", "kemonomimi", "貓耳", "猫耳", "獸耳", "耳"))
        or re.search(r"(^|_)ears?($|_)", n_clean)
    ):
        if any(k in n_clean for k in ("_r", "right", "右")):
            return "ear_right"
        if any(k in n_clean for k in ("_l", "left", "左")):
            return "ear_left"
        return "ear_left" if cx_norm < 0.5 else "ear_right"

    if any(k in n_clean for k in ("face", "臉", "脸", "顔")):
        return "face"
    if any(k in n_clean for k in ("head", "頭", "头")):
        return "head"
    if any(k in n_clean for k in ("neck", "脖", "頸", "首")):
        return "neck"
    if any(k in n_clean for k in ("body", "skin")):
        return "body"
    if any(k in n_clean for k in ("ribbon", "bow", "star", "pin", "clip", "acc", "飾", "饰", "蝴蝶結", "星", "リボン")):
        return "head_acc"
    if any(k in n_clean for k in ("bg", "background", "背景")):
        return "bg"
    return "custom"


NO_RIG = "none"  # `avatar_id` of a character that uses no drawing: the watch shows its own figure, the pages a letter
MAX_NAME = 24


def _safe_id(raw: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", raw).strip("_")
    return cleaned or "avatar"


def rig_id(raw: str | None) -> str:
    """The one way to write the id of a drawing: `_glm_` is `glm`. "" when nothing of it can be an id.

    Capital letters stay, because older drawings can have them. Compare what `RigManager.id_of` gives: otherwise
    `_none_` or `Glm` gets past a check and still means the same folder."""
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", raw or "").strip("_")
    return cleaned if re.search(r"[a-zA-Z0-9]", cleaned) else ""


def is_drawing(rig: Any) -> bool:
    """Whether everybody can use what this rig.json says: it has layers, and each one a picture. Whether the pictures are
    there is not looked at, because this is asked with every connection."""
    layers = rig.get("layers") if isinstance(rig, dict) else None
    return isinstance(layers, list) and bool(layers) and all(isinstance(x, dict) and isinstance(x.get("file"), str) and x["file"] for x in layers)


def clean_and_crop_layer(
    img: Image.Image,
    *,
    alpha_thresh: int = 16,
    min_component_px: int = 24,
    min_ratio_of_largest: float = 0.01,
) -> tuple[Image.Image, tuple[int, int, int, int]] | None:
    """Remove faint alpha dust (< alpha_thresh) and tiny disconnected speckles, then tightly crop."""
    rgba = img.convert("RGBA")
    arr = np.array(rgba, dtype=np.uint8)
    alpha = arr[:, :, 3]
    if int(alpha.max()) == 0:
        return None

    if int(alpha.max()) >= alpha_thresh:
        mask = alpha >= alpha_thresh
        arr[~mask] = 0

        # Scanline run-length 8-connected components to drop tiny segmentation noise islands
        h, _w = mask.shape
        runs: list[tuple[int, int, int]] = []
        row_ranges: list[tuple[int, int]] = []
        padded = np.pad(mask, ((0, 0), (1, 1)), constant_values=False)
        diffs = np.diff(padded.astype(np.int8), axis=1)
        for y in range(h):
            starts = np.flatnonzero(diffs[y] == 1)
            ends = np.flatnonzero(diffs[y] == -1)
            r0 = len(runs)
            for s, e in zip(starts.tolist(), ends.tolist()):
                runs.append((y, s, e))
            row_ranges.append((r0, len(runs)))

        n_runs = len(runs)
        if n_runs > 1:
            parent = list(range(n_runs))

            def _find(i: int) -> int:
                while parent[i] != i:
                    parent[i] = parent[parent[i]]
                    i = parent[i]
                return i

            def _union(i: int, j: int) -> None:
                ri, rj = _find(i), _find(j)
                if ri != rj:
                    parent[rj] = ri

            for y in range(1, h):
                p0, p1 = row_ranges[y - 1]
                c0, c1 = row_ranges[y]
                if p0 == p1 or c0 == c1:
                    continue
                pi = p0
                for ci in range(c0, c1):
                    _, cs, ce = runs[ci]
                    while pi < p1 and runs[pi][2] < cs:
                        pi += 1
                    pj = pi
                    while pj < p1 and runs[pj][1] <= ce:
                        _union(ci, pj)
                        pj += 1

            comp_area: dict[int, int] = {}
            for idx, (_, s, e) in enumerate(runs):
                r = _find(idx)
                comp_area[r] = comp_area.get(r, 0) + (e - s)

            max_area = max(comp_area.values())
            drop_limit = min(min_component_px, int(max_area * min_ratio_of_largest))
            if drop_limit > 0:
                for idx, (y, s, e) in enumerate(runs):
                    if comp_area[_find(idx)] <= drop_limit:
                        arr[y, s:e] = 0

    ys, xs = np.where(arr[:, :, 3] > 0)
    if len(ys) == 0:
        return None
    x0, y0 = int(xs.min()), int(ys.min())
    x1, y1 = int(xs.max()) + 1, int(ys.max()) + 1
    cropped = Image.fromarray(arr[y0:y1, x0:x1], mode="RGBA")
    return cropped, (x0, y0, x1, y1)


def default_physics(avatar_id: str) -> dict[str, Any]:
    return {
        "breath_amp": 1.0,
        "hair_sway": 1.0,
        "ear_sway": 1.0,
        "head_range": 1.0,
        "blush_tint": "#e879f9" if avatar_id in ("gemini", "hajimi") else "#f472b6",
        "blush_x": 0.50,
        "blush_y": 0.30,
        "blush_spread": 0.045,
        "mouth_x": 0.50,
        "mouth_y": 0.33,
        "eye_y": 0.27,
        "eye_spread": 0.06,
        "overlay_shy_eyes": True,
        "overlay_mouth": True,
    }


def compute_anchors_and_autofit(
    rig_layers: list[dict[str, Any]],
    canvas_w: int,
    canvas_h: int,
    avatar_id: str,
) -> tuple[dict[str, Any], dict[str, float], dict[str, Any]]:
    """Derive exact shared head/body/eye/mouth anchors & ideal Galaxy Watch 8 bust framing from parsed layers."""
    by_role: dict[str, list[dict[str, Any]]] = {}
    for layer in rig_layers:
        by_role.setdefault(layer["role"], []).append(layer)

    face = (by_role.get("face") or by_role.get("head") or [None])[0]
    neck = (by_role.get("neck") or [None])[0]
    mouth = (by_role.get("mouth") or [None])[0]
    eye_ref = (
        by_role.get("eyewhite")
        or by_role.get("iris")
        or by_role.get("eyelash")
        or by_role.get("eye_left")
        or by_role.get("eye_right")
        or [None]
    )[0]

    if face is not None:
        fx, fy, fw, fh = face["x"], face["y"], face["w"], face["h"]
    else:
        fx, fy, fw, fh = 0.36, 0.20, 0.28, 0.28

    face_cx = fx + fw * 0.5
    face_cy = fy + fh * 0.5

    # Shared head rotation pivot at neck junction so head tilts naturally without detaching facial parts!
    if neck is not None:
        head_pivot_x = neck["x"] + neck["w"] * 0.5
        head_pivot_y = neck["y"] + neck["h"] * 0.35
    else:
        head_pivot_x = face_cx
        head_pivot_y = fy + fh * 0.92

    body_pivot_x = head_pivot_x
    body_pivot_y = min(0.96, fy + fh * 2.5)

    if eye_ref is not None:
        eye_center_y = eye_ref["y"] + eye_ref["h"] * 0.58
        eye_box = [eye_ref["x"], eye_ref["y"], eye_ref["w"], eye_ref["h"]]
    else:
        eye_center_y = fy + fh * 0.48
        eye_box = [fx + fw * 0.12, fy + fh * 0.36, fw * 0.76, fh * 0.22]

    iris_ref = (by_role.get("iris") or [None])[0]
    iris_box = [iris_ref["x"], iris_ref["y"], iris_ref["w"], iris_ref["h"]] if iris_ref is not None else eye_box

    if mouth is not None:
        mouth_box = [mouth["x"], mouth["y"], mouth["w"], mouth["h"]]
        mouth_x = mouth["x"] + mouth["w"] * 0.5
        mouth_y = mouth["y"] + mouth["h"] * 0.55
    else:
        mouth_x = face_cx
        mouth_y = fy + fh * 0.76
        mouth_box = [mouth_x - fw * 0.11, mouth_y - fh * 0.05, fw * 0.22, fh * 0.10]

    anchors = {
        "head_pivot": [round(head_pivot_x, 5), round(head_pivot_y, 5)],
        "body_pivot": [round(body_pivot_x, 5), round(body_pivot_y, 5)],
        "eye_center_y": round(eye_center_y, 5),
        "eye_box": [round(v, 5) for v in eye_box],
        "iris_box": [round(v, 5) for v in iris_box],
        "face_box": [round(fx, 5), round(fy, 5), round(fw, 5), round(fh, 5)],
        "mouth_box": [round(v, 5) for v in mouth_box],
    }

    # Auto-frame bust inside the circular Galaxy Watch 8 display (keeps face below top clock & above mic pill!)
    aspect = canvas_w / max(1.0, float(canvas_h))
    base_w_frac = 1.0 if aspect >= 1.0 else aspect
    base_h_frac = (1.0 / aspect) if aspect >= 1.0 else 1.0

    if face is not None and fh > 0.04:
        # Target face height ≈ 0.245 of canvas (nice anime bust close-up on circular watch face)
        auto_scale = max(1.05, min(2.45, 0.245 / (fh * base_h_frac)))
        # Place face center at (0.50, 0.455) so hat/cat ears fit neatly beneath the Watch 8 clock!
        auto_offset_x = (0.50 - face_cx) * base_w_frac * auto_scale
        auto_offset_y = (0.465 - face_cy) * base_h_frac * auto_scale
    else:
        auto_scale = 1.08
        auto_offset_x = 0.0
        auto_offset_y = 0.04

    framing = {
        "scale": round(auto_scale, 3),
        "offset_x": round(max(-0.55, min(0.55, auto_offset_x)), 3),
        "offset_y": round(max(-0.55, min(0.90, auto_offset_y)), 3),
    }

    phys = default_physics(avatar_id)
    phys["blush_x"] = round(face_cx, 4)
    # Just over halfway from the eyes to the mouth. The face box is no use as a reference: how much forehead it
    # contains differs per drawing, which used to put the blush right beside the eyes. Keep in sync with portrait.js.
    phys["blush_y"] = round(eye_center_y + (mouth_y - eye_center_y) * 0.55, 4)
    phys["blush_spread"] = round(fw * 0.27, 4)
    phys["mouth_x"] = round(mouth_x, 4)
    phys["mouth_y"] = round(mouth_y, 4)
    phys["eye_y"] = round(eye_center_y, 4)
    # See-through's mouth layer is a closed smile line -> enable smooth talking open-mouth overlay automatically!
    phys["overlay_mouth"] = True

    return anchors, framing, phys


_ANCHOR_ROLES = ("face", "head", "neck", "mouth", "eyewhite", "iris", "eyelash", "eye_left", "eye_right")


def _anchor_inputs(layers: list[dict[str, Any]]) -> dict[str, tuple[Any, ...]]:
    """Box of the first layer of each role that compute_anchors_and_autofit() reads."""
    boxes: dict[str, tuple[Any, ...]] = {}
    for layer in layers:
        role = layer.get("role")
        if role in _ANCHOR_ROLES and role not in boxes:
            boxes[role] = tuple(layer.get(k) for k in ("x", "y", "w", "h"))
    return boxes


def _build_layer_entry(
    idx: int,
    name: str,
    filename: str,
    role: str,
    x_norm: float,
    y_norm: float,
    w_norm: float,
    h_norm: float,
) -> dict[str, Any]:
    defaults = ROLE_DEFAULTS.get(role, ROLE_DEFAULTS["custom"])
    return {
        "id": f"layer_{idx:02d}",
        "name": name,
        "file": filename,
        "role": role,
        "visible": True,
        "z_index": idx,
        "x": round(x_norm, 5),
        "y": round(y_norm, 5),
        "w": round(w_norm, 5),
        "h": round(h_norm, 5),
        **defaults,
    }


def _one_at_a_time(change: Callable[..., Any]) -> Callable[..., Any]:
    """The workshop changes drawings in the event loop, and a download does in a thread (`Drawings`)."""

    @wraps(change)
    def alone(self: RigManager, *args: Any, **kw: Any) -> Any:
        with self.changing:
            return change(self, *args, **kw)

    return alone


class RigManager:
    """Manages 2.5D layered mesh rigs (See-through PSD / transparent PNGs) for Web Rig Studio & Watch 8 OTA sync."""

    def __init__(self, base_dir: Path | None = None) -> None:
        self._dir = base_dir or RIGS_DIR
        self._dir.mkdir(parents=True, exist_ok=True)
        self._faces: dict[str, tuple[int, bytes]] = {}
        self.changing = threading.RLock()  # only for the moment of a change: the event loop waits for it
        for old in self._dir.glob(".backup_*"):  # it was put aside for a new one that never took its place
            place = self._dir / old.name.removeprefix(".backup_").rpartition("_")[0]
            if not place.exists():
                with contextlib.suppress(OSError):
                    os.rename(old, place)

    @property
    def folder(self) -> Path:
        return self._dir

    def id_of(self, raw: str | None) -> str:
        """The id as its folder has it. Windows takes `Glm` for the folder `glm`, so it is `glm` everywhere."""
        wanted = rig_id(raw)
        if not wanted or not self._dir.is_dir():
            return wanted
        names = [p.name for p in self._dir.iterdir()]
        return wanted if wanted in names else next((n for n in names if n.lower() == wanted.lower()), wanted)

    def _avatar_dir(self, avatar_id: str) -> Path:
        return self._dir / (self.id_of(avatar_id) or "_")  # a folder that never exists: no id begins with it

    def _rig_json_path(self, avatar_id: str) -> Path:
        return self._avatar_dir(avatar_id) / "rig.json"

    def has_rig(self, avatar_id: str) -> bool:
        return is_there(self._rig_json_path(avatar_id))  # no mistake: ours would take its place (`Drawings`)

    def get_rig(self, avatar_id: str) -> dict[str, Any] | None:
        p = self._rig_json_path(avatar_id)
        if not p.exists():
            return None
        try:
            rig = json.loads(p.read_text(encoding="utf-8"))
            if not is_drawing(rig):
                return None
            # Backfill anchors if an older rig.json was saved prior to shared-pivot rigging
            if "anchors" not in rig:
                anchors, _, _ = compute_anchors_and_autofit(
                    rig["layers"],
                    rig.get("canvas_w", 1024),
                    rig.get("canvas_h", 1024),
                    avatar_id,
                )
                rig["anchors"] = anchors
            return rig
        except Exception:
            return None

    def list_rigs(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self._dir.exists():
            for sub in self._dir.iterdir():
                if sub.is_dir() and not sub.name.startswith("."):
                    rig = self.get_rig(sub.name)
                    if rig:
                        out[sub.name] = {
                            "avatar_id": sub.name,
                            "name": str(rig.get("name") or ""),
                            "version": rig.get("version", 0),
                            "layer_count": len(rig.get("layers", [])),
                            "canvas_w": rig.get("canvas_w", 1024),
                            "canvas_h": rig.get("canvas_h", 1024),
                        }
        return out

    def get_layer_image_path(self, avatar_id: str, filename: str) -> Path | None:
        safe_file = Path(filename).name
        p = self._avatar_dir(avatar_id) / safe_file
        return p if p.exists() and p.is_file() else None

    def face_webp(self, avatar_id: str) -> bytes | None:
        """Small square picture of the face for lists, drawn from the rig's own layers; kept until the rig changes."""
        rig = self.get_rig(avatar_id)
        box = ((rig or {}).get("anchors") or {}).get("face_box")
        if rig is None or not box:
            return None
        key, version = self.id_of(avatar_id), int(rig.get("version") or 0)
        cached = self._faces.get(key)
        if cached is not None and cached[0] == version:
            return cached[1]

        cw, ch = rig.get("canvas_w", 1024), rig.get("canvas_h", 1024)
        fx, fy, fw, fh = box[0] * cw, box[1] * ch, box[2] * cw, box[3] * ch
        chin, fh = fy + fh, max(fh, fw * 1.15)  # the forehead may not be drawn where hair covers it, and her face came out larger (C-74)
        side = max(8, round(max(fw, fh) * 1.8))  # leaves room for bangs and hats
        left, top = fx + fw / 2 - side / 2, chin - fh * 0.6 - side / 2
        face = Image.new("RGBA", (side, side))
        for layer in rig.get("layers", []):
            if layer.get("visible") is False or layer.get("emotion_only"):
                continue
            path = self.get_layer_image_path(avatar_id, layer.get("file", ""))
            if path is None:
                continue
            x, y = round(layer["x"] * cw - left), round(layer["y"] * ch - top)
            w, h = max(1, round(layer["w"] * cw)), max(1, round(layer["h"] * ch))
            if x >= side or y >= side or x + w <= 0 or y + h <= 0:
                continue
            with Image.open(path) as img:
                part = img.convert("RGBA")
            if part.size != (w, h):
                part = part.resize((w, h), Image.Resampling.LANCZOS)
            on_top = Image.new("RGBA", face.size)
            on_top.paste(part, (x, y))
            face.alpha_composite(on_top)
        face.thumbnail((192, 192), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        face.save(out, "WEBP", quality=86, method=4)
        self._faces[key] = (version, out.getvalue())
        return self._faces[key][1]

    def new_id(self, name: str, taken: Iterable[str]) -> str:
        """For a drawing that is added. `taken`: what characters refer to, so that nobody gets it without being asked."""
        base = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:32] or "drawing"
        self._dir.mkdir(parents=True, exist_ok=True)
        used = {x.lower() for x in (NO_RIG, *taken, *(p.name for p in self._dir.iterdir()))}
        return next(i for i in (base, *(f"{base}_{n}" for n in range(2, 10_000))) if i not in used)

    @_one_at_a_time
    def rename(self, avatar_id: str, name: str) -> dict[str, Any]:
        """The version stays: nothing changes for the watch."""
        rig = self.get_rig(avatar_id)
        if rig is None:
            raise FileNotFoundError(tr("找不到此立繪"))
        name = " ".join(name.split())[:MAX_NAME]
        if not name:
            raise ValueError(tr("請輸入立繪名稱"))
        rig["name"] = name
        self._save_rig(avatar_id, rig)
        return rig

    @_one_at_a_time
    def update_rig(self, avatar_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        rig = self.get_rig(avatar_id)
        if rig is None:
            raise FileNotFoundError(tr("Rig '{avatar_id}' 尚未匯入素材", avatar_id=avatar_id))
        if "framing" in patch and isinstance(patch["framing"], dict):
            rig["framing"] = {**rig.get("framing", {}), **patch["framing"]}
        if "physics" in patch and isinstance(patch["physics"], dict):
            rig["physics"] = {**rig.get("physics", {}), **patch["physics"]}
        if "layers" in patch and isinstance(patch["layers"], list):
            old_layers = rig.get("layers", [])
            if sorted(str(x.get("file")) if isinstance(x, dict) else "" for x in patch["layers"]) != sorted(str(x.get("file")) for x in old_layers):
                raise ValueError(tr("立繪的圖層已變更，請重新載入頁面"))  # brought in again in another window: these are of the drawing before
            existing_by_id = {l["id"]: l for l in old_layers}
            new_layers = []
            for idx, item in enumerate(patch["layers"]):
                lid = item.get("id", f"layer_{idx:02d}")
                base = existing_by_id.get(lid, {})
                merged = {**base, **item}
                role = merged.get("role", "custom")
                if role not in VALID_ROLES:
                    role = "custom"
                merged["role"] = role
                # Keep a hand-set group (e.g. the fox tail is back_hair that moves with the body) unless the role changed
                if base.get("role") == role and base.get("group"):
                    merged["group"] = base["group"]
                else:
                    merged["group"] = ROLE_DEFAULTS.get(role, ROLE_DEFAULTS["custom"])["group"]
                merged["z_index"] = idx
                new_layers.append(merged)
            rig["layers"] = new_layers
            # Rig Studio posts every layer on each save, even when only the framing changed. Recompute anchors only
            # when their inputs changed, or hand-calibrated pivots and eye/face boxes are silently lost.
            if not rig.get("anchors") or _anchor_inputs(new_layers) != _anchor_inputs(old_layers):
                anchors, _, _ = compute_anchors_and_autofit(
                    rig["layers"],
                    rig.get("canvas_w", 1024),
                    rig.get("canvas_h", 1024),
                    avatar_id,
                )
                rig["anchors"] = anchors
        rig["version"] = int(time.time() * 1000)
        self._save_rig(avatar_id, rig)
        return rig

    def delete_rig(self, avatar_id: str) -> bool:
        ad = self._avatar_dir(avatar_id)
        if not is_there(ad):
            return False
        gone = self._dir / f".deleted_{ad.name}_{uuid.uuid4().hex[:8]}"
        os.rename(ad, gone)  # at once and as a whole, or not at all
        shutil.rmtree(gone, ignore_errors=True)
        return True

    def _save_rig(self, avatar_id: str, rig: dict[str, Any]) -> None:
        ad = self._avatar_dir(avatar_id)
        ad.mkdir(parents=True, exist_ok=True)
        atomic_write_json(self._rig_json_path(avatar_id), rig)

    def _create_staging_dir(self, avatar_id: str) -> Path:
        """Create an isolated staging folder on the same filesystem so failed imports never wipe the live rig."""
        self._dir.mkdir(parents=True, exist_ok=True)
        staging = self._dir / f".staging_{self.id_of(avatar_id)}_{uuid.uuid4().hex[:8]}"
        staging.mkdir(parents=True, exist_ok=True)
        return staging

    @_one_at_a_time
    def _commit_staging_dir(self, avatar_id: str, staging_dir: Path, rig: dict[str, Any]) -> None:
        """Write rig.json into staging and atomically swap it into the live avatar folder (rollback on error)."""
        if name := rig.get("name") or (self.get_rig(avatar_id) or {}).get("name"):
            rig["name"] = name  # other layers, but the same drawing
        atomic_write_json(staging_dir / "rig.json", rig)
        dest = self._avatar_dir(avatar_id)
        backup: Path | None = None
        if dest.exists():
            backup = self._dir / f".backup_{self.id_of(avatar_id)}_{uuid.uuid4().hex[:8]}"
            os.rename(dest, backup)
        try:
            os.rename(staging_dir, dest)
        except Exception:
            if backup is not None and not os.path.exists(dest):  # also when nobody can say
                try:
                    os.rename(backup, dest)
                except OSError as exc:
                    logger.error("The drawing %s is still in %s", avatar_id, backup)
                    raise RuntimeError(tr("原本的立繪暫時無法復原，重新啟動 Gateway 後將自動復原")) from exc
            raise
        if backup is not None and backup.exists():
            shutil.rmtree(backup, ignore_errors=True)

    def import_psd(self, avatar_id: str, psd_bytes: bytes, name: str = "") -> dict[str, Any]:
        """Parse a See-through / Photoshop .psd file into watch-ready transparent PNG layers + rig.json."""
        from psd_tools import PSDImage

        psd = PSDImage.open(io.BytesIO(psd_bytes))
        orig_w = max(1, psd.width)
        orig_h = max(1, psd.height)
        scale = min(1.0, MAX_WATCH_CANVAS / float(max(orig_w, orig_h)))
        canvas_w = max(1, int(round(orig_w * scale)))
        canvas_h = max(1, int(round(orig_h * scale)))

        flat_layers = []

        def _walk(group) -> None:
            for layer in group:
                if not layer.is_visible():
                    continue
                if layer.is_group():
                    _walk(layer)
                else:
                    flat_layers.append(layer)

        _walk(psd)
        if not flat_layers:
            raise ValueError(tr("PSD 中找不到任何可見的圖層"))

        staging_dir = self._create_staging_dir(avatar_id)
        rig_layers: list[dict[str, Any]] = []
        idx = 0
        try:
            for layer in flat_layers:
                try:
                    img = layer.composite()
                except Exception as exc:
                    if not layer.has_pixels():  # only settings, such as brighter or darker
                        continue
                    raise ValueError(tr("無法讀取圖層「{name}」", name=layer.name)) from exc
                if img is None:
                    continue
                cleaned = clean_and_crop_layer(img)
                if cleaned is None:
                    continue
                cropped, alpha_bbox = cleaned
                lx0, ly0, lx1, ly1 = alpha_bbox
                abs_x0 = (layer.left + lx0) * scale
                abs_y0 = (layer.top + ly0) * scale
                abs_w = max(1.0, (lx1 - lx0) * scale)
                abs_h = max(1.0, (ly1 - ly0) * scale)

                out_w = max(1, int(round(abs_w)))
                out_h = max(1, int(round(abs_h)))
                if cropped.width != out_w or cropped.height != out_h:
                    cropped = cropped.resize((out_w, out_h), Image.Resampling.LANCZOS)

                layer_name = (layer.name or f"layer_{idx}").strip()
                cx_norm = (abs_x0 + abs_w * 0.5) / float(canvas_w)
                role = classify_layer_role(layer_name, cx_norm)
                filename = f"{idx:02d}_{_safe_id(layer_name)[:28]}.png"
                cropped.save(staging_dir / filename, format="PNG", optimize=True)

                rig_layers.append(
                    _build_layer_entry(
                        idx=idx,
                        name=layer_name,
                        filename=filename,
                        role=role,
                        x_norm=abs_x0 / float(canvas_w),
                        y_norm=abs_y0 / float(canvas_h),
                        w_norm=out_w / float(canvas_w),
                        h_norm=out_h / float(canvas_h),
                    )
                )
                idx += 1

            if not rig_layers:
                raise ValueError(tr("PSD 中所有可見圖層皆為透明空白"))

            anchors, framing, phys = compute_anchors_and_autofit(rig_layers, canvas_w, canvas_h, avatar_id)
            rig = {
                "avatar_id": self.id_of(avatar_id),
                "name": name,
                "version": int(time.time() * 1000),
                "canvas_w": canvas_w,
                "canvas_h": canvas_h,
                "anchors": anchors,
                "framing": framing,
                "physics": phys,
                "layers": rig_layers,
            }
            self._commit_staging_dir(avatar_id, staging_dir, rig)
        except Exception:
            shutil.rmtree(staging_dir, ignore_errors=True)
            raise
        logger.info("Imported PSD rig '%s': %d layers (%dx%d)", avatar_id, len(rig_layers), canvas_w, canvas_h)
        return rig

    def import_pngs(self, avatar_id: str, files: list[tuple[str, bytes]], name: str = "") -> dict[str, Any]:
        """Import 1 or more transparent PNG layers (sorted by filename prefix) into a watch-ready 2.5D rig."""
        if not files:
            raise ValueError(tr("未提供任何 PNG 圖層"))

        sorted_files = sorted(files, key=lambda pair: pair[0].lower())
        decoded: list[tuple[str, Image.Image]] = []
        max_w = 1
        max_h = 1
        for fname, raw in sorted_files:
            if not raw:
                raise ValueError(tr("「{name}」沒有內容", name=fname))
            try:
                img = Image.open(io.BytesIO(raw), formats=("PNG",)).convert("RGBA")
            except Exception as exc:
                raise ValueError(tr("「{name}」不是可讀取的 PNG", name=fname)) from exc
            decoded.append((fname, img))
            max_w = max(max_w, img.width)
            max_h = max(max_h, img.height)

        scale = min(1.0, MAX_WATCH_CANVAS / float(max(max_w, max_h)))
        canvas_w = max(1, int(round(max_w * scale)))
        canvas_h = max(1, int(round(max_h * scale)))

        staging_dir = self._create_staging_dir(avatar_id)
        rig_layers: list[dict[str, Any]] = []
        idx = 0
        try:
            for fname, img in decoded:
                cleaned = clean_and_crop_layer(img)
                if cleaned is None:
                    continue
                cropped, alpha_bbox = cleaned
                lx0, ly0, lx1, ly1 = alpha_bbox

                abs_x0 = lx0 * scale
                abs_y0 = ly0 * scale
                out_w = max(1, int(round((lx1 - lx0) * scale)))
                out_h = max(1, int(round((ly1 - ly0) * scale)))
                if cropped.width != out_w or cropped.height != out_h:
                    cropped = cropped.resize((out_w, out_h), Image.Resampling.LANCZOS)

                stem = Path(fname).stem
                cx_norm = (abs_x0 + out_w * 0.5) / float(canvas_w)
                role = classify_layer_role(stem, cx_norm) if len(decoded) > 1 else "face"
                filename = f"{idx:02d}_{_safe_id(stem)[:28]}.png"
                cropped.save(staging_dir / filename, format="PNG", optimize=True)

                rig_layers.append(
                    _build_layer_entry(
                        idx=idx,
                        name=stem,
                        filename=filename,
                        role=role,
                        x_norm=abs_x0 / float(canvas_w),
                        y_norm=abs_y0 / float(canvas_h),
                        w_norm=out_w / float(canvas_w),
                        h_norm=out_h / float(canvas_h),
                    )
                )
                idx += 1

            if not rig_layers:
                raise ValueError(tr("上傳的 PNG 圖層皆為透明空白"))

            anchors, framing, phys = compute_anchors_and_autofit(rig_layers, canvas_w, canvas_h, avatar_id)
            rig = {
                "avatar_id": self.id_of(avatar_id),
                "name": name,
                "version": int(time.time() * 1000),
                "canvas_w": canvas_w,
                "canvas_h": canvas_h,
                "anchors": anchors,
                "framing": framing,
                "physics": phys,
                "layers": rig_layers,
            }
            self._commit_staging_dir(avatar_id, staging_dir, rig)
        except Exception:
            shutil.rmtree(staging_dir, ignore_errors=True)
            raise
        logger.info("Imported PNG rig '%s': %d layers (%dx%d)", avatar_id, len(rig_layers), canvas_w, canvas_h)
        return rig
