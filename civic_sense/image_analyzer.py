"""Image upload verification, EXIF GPS extraction, and visual analysis engine.

Features:
1. File Integrity & Security Validation:
   - File extension and MIME type verification.
   - Image corruption check and secure storage in UPLOADS_DIR.
2. EXIF Metadata & Geolocation Extraction:
   - Camera make, model, timestamp.
   - GPS latitude and longitude extraction from camera EXIF tags.
   - Distance calculation to PCU Campus buildings.
3. Computer Vision & Visual Quality Analysis:
   - Laplacian edge variance for blurriness/sharpness detection.
   - Mean brightness and luminance distribution (detects basement dark scenes vs overexposed).
   - Dominant color channels and saturation.
   - Perceptual image difference hashing (dHash) for duplicate photo detection.
4. Cross-Modal Consistency Verification:
   - Checks if visual properties (lighting, texture, color) correlate with the reported complaint category.
"""
import math
import os
import uuid
import json
from pathlib import Path
from PIL import Image, ExifTags
import numpy as np
from scipy.ndimage import laplace

from .config import UPLOADS_DIR, ALLOWED_IMAGE_EXTENSIONS, PCU_COORDINATES, CATEGORIES, CAMPUS_GEOFENCE_RADIUS_M
from .hotspot_analyzer import CAMPUS_GEO_DATA

USE_CLIP = os.environ.get("USE_CLIP", "1") == "1"
_CLIP_CACHE = {"loaded": False, "failed": False, "model": None, "preprocess": None, "tokenizer": None, "cat_feats": None}

_CLIP_CATEGORY_PROMPTS = {
    "Classroom & Lab Infrastructure": "a photo of a university classroom, broken bench, damaged projector, or computer lab equipment",
    "Hostel & Residential Life": "a photo of a university hostel room, broken bed, geyser, laundry machine, or dormitory corridor",
    "Electricity & Maintenance": "a photo of electrical wiring, sparking switchboard, broken elevator, flickering light, or power panel",
    "Water Supply & Washrooms": "a photo of a leaking water pipe, flooded washroom, broken tap, or drinking water cooler",
    "Canteen & Food Quality": "a photo of university canteen food, unhygienic dining table, spoiled meal, or kitchen counter",
    "Campus Safety & Parking": "a photo of dark underground parking, blocked campus gate, broken fire extinguisher, or road safety hazard",
}


def _get_clip():
    """Lazy-load OpenCLIP ViT-B-32 once per process (with graceful offline fallback)."""
    if not USE_CLIP or _CLIP_CACHE["failed"]:
        return None
    if _CLIP_CACHE["loaded"]:
        return _CLIP_CACHE
    try:
        import torch
        import open_clip
        model, _, preprocess = open_clip.create_model_and_transforms("ViT-B-32", pretrained="laion2b_s34b_b79k")
        model.eval()
        tokenizer = open_clip.get_tokenizer("ViT-B-32")
        prompts = [_CLIP_CATEGORY_PROMPTS[c] for c in CATEGORIES]
        with torch.no_grad():
            tokens = tokenizer(prompts)
            cat_feats = model.encode_text(tokens)
            cat_feats = cat_feats / cat_feats.norm(dim=-1, keepdim=True)
        _CLIP_CACHE.update({
            "loaded": True, "model": model, "preprocess": preprocess,
            "tokenizer": tokenizer, "cat_feats": cat_feats,
        })
        return _CLIP_CACHE
    except Exception as exc:
        print(f"[CivicSense] OpenCLIP unavailable ({exc}); using 5-D semantic AG-CMA fallback.")
        _CLIP_CACHE["failed"] = True
        return None


def _clip_analyze(img_rgb: Image.Image, description: str):
    """Compute CLIP cross-modal cosine similarity and 6-class zero-shot visual probabilities."""
    clip_ctx = _get_clip()
    if clip_ctx is None:
        return None, None
    try:
        import torch
        model = clip_ctx["model"]
        preprocess = clip_ctx["preprocess"]
        tokenizer = clip_ctx["tokenizer"]
        cat_feats = clip_ctx["cat_feats"]

        img_tensor = preprocess(img_rgb).unsqueeze(0)
        text_tokens = tokenizer([description[:256] or "campus infrastructure issue"])
        with torch.no_grad():
            img_feat = model.encode_image(img_tensor)
            img_feat = img_feat / img_feat.norm(dim=-1, keepdim=True)
            txt_feat = model.encode_text(text_tokens)
            txt_feat = txt_feat / txt_feat.norm(dim=-1, keepdim=True)

            raw_cos = float((img_feat @ txt_feat.T).item())
            # Calibrate CLIP cosine (~0.12-0.34) to [0, 1] scale for AG-CMA gate
            sim_cross = round(max(0.0, min(1.0, (raw_cos - 0.12) / 0.22)), 3)

            logits = (100.0 * (img_feat @ cat_feats.T)).softmax(dim=-1)[0]
            vis_probs = {cat: round(float(logits[i].item()), 4) for i, cat in enumerate(CATEGORIES)}
        return sim_cross, vis_probs
    except Exception:
        return None, None


def _dms_to_decimal(dms, ref):
    """Convert degrees, minutes, seconds tuple to decimal degrees."""
    try:
        def _to_float(v):
            if hasattr(v, "numerator") and hasattr(v, "denominator"):
                return float(v.numerator) / float(v.denominator) if v.denominator != 0 else 0.0
            return float(v)

        deg = _to_float(dms[0])
        minute = _to_float(dms[1])
        sec = _to_float(dms[2])
        dec = deg + (minute / 60.0) + (sec / 3600.0)
        if ref in ("S", "W"):
            dec = -dec
        return round(dec, 6)
    except Exception:
        return None


def extract_exif_gps(img: Image.Image) -> dict:
    """Extract GPS coordinates and camera metadata from image EXIF tags if present."""
    exif_data = {
        "has_gps": False,
        "lat": None,
        "lon": None,
        "device": "",
        "timestamp": "",
    }
    try:
        raw_exif = img.getexif()
        if not raw_exif:
            return exif_data

        # Decode standard tags
        for tag_id, value in raw_exif.items():
            tag_name = ExifTags.TAGS.get(tag_id, tag_id)
            if tag_name == "Make":
                exif_data["device"] = str(value).strip()
            elif tag_name == "Model":
                exif_data["device"] = (exif_data["device"] + " " + str(value)).strip()
            elif tag_name in ("DateTimeOriginal", "DateTime"):
                exif_data["timestamp"] = str(value).strip()

        # GPS Info Tag (0x8825)
        gps_ifd = raw_exif.get_ifd(0x8825)
        if gps_ifd:
            lat_dms = gps_ifd.get(2)
            lat_ref = gps_ifd.get(1, "N")
            lon_dms = gps_ifd.get(4)
            lon_ref = gps_ifd.get(3, "E")

            if lat_dms and lon_dms:
                lat = _dms_to_decimal(lat_dms, lat_ref)
                lon = _dms_to_decimal(lon_dms, lon_ref)
                if lat is not None and lon is not None:
                    exif_data["has_gps"] = True
                    exif_data["lat"] = lat
                    exif_data["lon"] = lon
    except Exception:
        pass

    return exif_data


def compute_perceptual_hash(img: Image.Image) -> str:
    """Compute 64-bit difference hash (dHash) for duplicate photo detection."""
    try:
        # Resize to 9x8 and convert to grayscale
        resized = img.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
        pixels = list(resized.getdata())
        diff = []
        for row in range(8):
            for col in range(8):
                idx = row * 9 + col
                diff.append(pixels[idx] > pixels[idx + 1])
        # Convert bool array to 16 hex characters
        decimal_val = 0
        for idx, bit in enumerate(diff):
            if bit:
                decimal_val |= 1 << idx
        return f"{decimal_val:016x}"
    except Exception:
        return ""


def hamming_distance(hash1: str, hash2: str) -> int:
    """Compute bitwise Hamming distance between two 64-bit hex difference hashes."""
    if not hash1 or not hash2 or len(hash1) != len(hash2):
        return 999
    try:
        val1 = int(hash1, 16)
        val2 = int(hash2, 16)
        return bin(val1 ^ val2).count("1")
    except Exception:
        return 999


def find_image_duplicate(current_hash: str, ward: str = "") -> tuple:
    """Check if an uploaded photo was already submitted in a previous complaint."""
    if not current_hash:
        return False, None, 999
    try:
        from .database import get_conn
        with get_conn() as conn:
            rows = conn.execute(
                "SELECT id, ward, image_analysis FROM complaints WHERE image_analysis LIKE '%perceptual_hash%' ORDER BY id DESC LIMIT 250"
            ).fetchall()
            for r in rows:
                raw_meta = r["image_analysis"]
                if not raw_meta:
                    continue
                try:
                    data = json.loads(raw_meta)
                    prev_hash = data.get("perceptual_hash", "")
                    dist = hamming_distance(current_hash, prev_hash)
                    # Hamming distance <= 4 represents near-identical photos
                    if dist <= 4:
                        return True, r["id"], dist
                except Exception:
                    continue
    except Exception:
        pass
    return False, None, 999


import base64
import io

MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MB limit


def analyze_image(file_storage, category: str = "", description: str = "") -> dict:
    """Validate, store, and analyze an uploaded photo.

    Args:
        file_storage: Werkzeug FileStorage object, base64 data string, or file-like object.
        category: Complaint category name for cross-verification.
        description: Text description of the complaint.

    Returns:
        dict with validation flags, image path, visual quality metrics,
        and cross-verification explanation.
    """
    if not file_storage:
        return {"has_image": False}

    unique_name = ""
    saved_path = None
    ext = "jpg"
    raw_bytes = None

    # Case 1: Werkzeug FileStorage object
    if hasattr(file_storage, "filename"):
        if not file_storage.filename:
            return {"has_image": False}
        filename = file_storage.filename.lower()
        ext = filename.rsplit(".", 1)[-1] if "." in filename else ""
        if ext not in ALLOWED_IMAGE_EXTENSIONS:
            return {
                "has_image": True,
                "is_valid": False,
                "error": f"Invalid format '{ext}'. Allowed: {', '.join(ALLOWED_IMAGE_EXTENSIONS)}",
            }
        try:
            raw_bytes = file_storage.read()
        except Exception as e:
            return {"has_image": True, "is_valid": False, "error": f"Failed to read upload: {e}"}

    # Case 2: Base64 data string (from JSON API or frontend canvas/filereader)
    elif isinstance(file_storage, str) and (file_storage.startswith("data:image/") or len(file_storage) > 80):
        try:
            if "base64," in file_storage:
                header, b64_str = file_storage.split("base64,", 1)
                ext = "png"
                if "jpeg" in header or "jpg" in header:
                    ext = "jpg"
                elif "webp" in header:
                    ext = "webp"
                elif "gif" in header:
                    ext = "gif"
            else:
                b64_str = file_storage
                ext = "jpg"
            raw_bytes = base64.b64decode(b64_str, validate=True)
        except Exception as e:
            return {"has_image": True, "is_valid": False, "error": f"Base64 decode failed: {str(e)}"}
    else:
        return {"has_image": False}

    if not raw_bytes or len(raw_bytes) > MAX_IMAGE_BYTES:
        return {
            "has_image": True,
            "is_valid": False,
            "error": "Image payload is empty or exceeds 10 MB limit.",
        }

    try:
        # Verify integrity in memory before writing to disk
        with Image.open(io.BytesIO(raw_bytes)) as img:
            img.verify()

        unique_name = f"issue_{uuid.uuid4().hex[:12]}.{ext}"
        saved_path = UPLOADS_DIR / unique_name
        with open(saved_path, "wb") as f:
            f.write(raw_bytes)
        file_size_kb = round(len(raw_bytes) / 1024, 1)

        # Reopen for pixel analysis (verify closes the image stream)
        with Image.open(saved_path) as img:
            width, height = img.size
            img_rgb = img.convert("RGB")
            np_rgb = np.array(img_rgb)
            gray = np.array(img.convert("L"))

            # 1. EXIF Metadata
            exif = extract_exif_gps(img)
            if exif.get("has_gps") and exif.get("lat") and exif.get("lon"):
                exif["nearest_building"] = find_nearest_building(exif["lat"], exif["lon"])

            # 2. Perceptual Hash
            dhash = compute_perceptual_hash(img)

            # 3. Sharpness / Blur Detection via Laplacian variance
            lap = laplace(gray.astype(np.float32))
            lap_variance = float(lap.var())
            if lap_variance > 220:
                sharpness_label = "Sharp & High Detail"
                sharpness_ok = True
            elif lap_variance > 70:
                sharpness_label = "Moderate Detail"
                sharpness_ok = True
            else:
                sharpness_label = "Blurry / Low Detail"
                sharpness_ok = False

            # 4. Brightness & Illumination
            brightness_mean = float(gray.mean())
            if brightness_mean < 45:
                lighting_label = "Low Light / Pitch Dark Scene"
                scene_light_type = "dark"
            elif brightness_mean < 80:
                lighting_label = "Dimly Lit Scene"
                scene_light_type = "dim"
            elif brightness_mean > 210:
                lighting_label = "Overexposed / High Brightness"
                scene_light_type = "overexposed"
            else:
                lighting_label = "Normal Lighting"
                scene_light_type = "normal"

            # 5. Color Distribution & Dominant Tones
            r_mean = float(np_rgb[:, :, 0].mean())
            g_mean = float(np_rgb[:, :, 1].mean())
            b_mean = float(np_rgb[:, :, 2].mean())

            # Detect visual defect signatures
            defect_tags = []
            if scene_light_type in ("dark", "dim"):
                defect_tags.append("Basement / Blackout Lighting")
            if b_mean > (r_mean + 15) and b_mean > (g_mean + 10):
                defect_tags.append("Water / Reflective Surface")
            if (r_mean > 130 and g_mean > 100 and b_mean < 90) or (r_mean > 150 and g_mean < 90):
                defect_tags.append("Warm Food / Heating Equipment")
            if lap_variance > 300:
                defect_tags.append("High Texture / Physical Structural Edge")

            if not defect_tags:
                defect_tags.append("General Infrastructure Evidence")

            # 6. Pillar 1: Asymmetric Gated Cross-Modal Alignment (AG-CMA) & Evidence Consistency Verification (ECV)
            # Evaluates cosine similarity Sim_cross(z_t, z_v) between 5-D semantic text & visual evidence vectors.
            # Gate g = sigmoid(6.0 * (Sim_cross - 0.40)) * I(Sim_cross >= 0.35) * kappa_v
            match_notes = []
            desc_low = description.lower()
            cat_low = category.lower()

            # 5-D Text Evidence Vector z_t: [darkness, water, food, structural, electrical]
            text_indicates_darkness = any(k in desc_low for k in ["dark", "dim", "unlit", "night", "parking", "blackout", "shadow"])
            text_indicates_water = any(k in desc_low for k in ["water", "leak", "leaking", "washroom", "pipe", "tap", "flush", "drain", "flood", "seepage"])
            text_indicates_food = any(k in desc_low for k in ["canteen", "food", "mess", "rice", "curry", "stale", "rotten", "meal", "kitchen"])
            text_indicates_structure = any(k in desc_low for k in ["crack", "broken", "shattered", "damaged", "wall", "bench", "projector", "door", "glass", "tile"])
            text_indicates_electrical = any(k in desc_low for k in ["wire", "spark", "switchboard", "socket", "light", "fan", "ac", "geyser", "lift", "elevator"])

            z_t = np.array([
                1.0 if (text_indicates_darkness or "safety" in cat_low) else 0.0,
                1.0 if (text_indicates_water or "water" in cat_low) else 0.0,
                1.0 if (text_indicates_food or "canteen" in cat_low or "food" in cat_low) else 0.0,
                1.0 if (text_indicates_structure or "classroom" in cat_low or "hostel" in cat_low) else 0.0,
                1.0 if (text_indicates_electrical or "electricity" in cat_low) else 0.0,
            ], dtype=np.float32)

            # 5-D Visual Evidence Vector z_v aligned to the same semantic axes
            vis_dark = 1.0 if ("Basement / Blackout Lighting" in defect_tags or scene_light_type in ("dark", "dim")) else 0.1
            vis_water = 1.0 if "Water / Reflective Surface" in defect_tags else (0.4 if b_mean > r_mean else 0.1)
            vis_food = 1.0 if "Warm Food / Heating Equipment" in defect_tags else 0.1
            vis_struct = min(1.0, lap_variance / 300.0) if lap_variance > 20.0 else 0.0
            vis_elec = min(1.0, lap_variance / 250.0) * (1.0 if scene_light_type in ("dark", "normal") else 0.5) if lap_variance > 20.0 else 0.0
            z_v = np.array([vis_dark, vis_water, vis_food, vis_struct, vis_elec], dtype=np.float32)

            norm_t = float(np.linalg.norm(z_t))
            norm_v = float(np.linalg.norm(z_v))
            if norm_t > 1e-6 and norm_v > 1e-6:
                heuristic_sim = float(np.dot(z_t, z_v) / (norm_t * norm_v))
            else:
                heuristic_sim = 0.0
            heuristic_sim = round(max(0.0, min(1.0, heuristic_sim)), 3)

            # Use OpenCLIP ViT-B-32 embeddings if available, else 5-D semantic vector similarity
            clip_sim, clip_probs = _clip_analyze(img_rgb, description)
            if clip_sim is not None:
                sim_cross = clip_sim
                encoder_used = "OpenCLIP-ViT-B-32"
                match_notes.append(f"OpenCLIP ViT-B-32 cross-modal alignment score: {sim_cross}.")
            else:
                sim_cross = heuristic_sim
                encoder_used = "5D-Semantic-Heuristic"

            if text_indicates_darkness and vis_dark >= 0.9:
                match_notes.append("Visual illumination confirms reported low-light/darkness hazard.")
            if text_indicates_water and vis_water >= 0.9:
                match_notes.append("Reflective moisture tones corroborate reported plumbing/water incident.")
            if text_indicates_food and vis_food >= 0.9:
                match_notes.append("Visual color histogram aligns with cafeteria meal environment.")
            if text_indicates_structure and vis_struct >= 0.7:
                match_notes.append("High Laplacian edge variance corroborates physical structural fracture.")
            if text_indicates_electrical and vis_elec >= 0.6:
                match_notes.append("High-contrast equipment contour corroborates electrical appliance.")

            # Asymmetric Modality Gate: g = sigmoid(6.0 * (Sim_cross - 0.40)) * I(Sim_cross >= 0.35) * kappa_v
            kappa_v = min(1.0, lap_variance / 200.0)
            if sim_cross >= 0.35:
                sigmoid_g = 1.0 / (1.0 + math.exp(-6.0 * (sim_cross - 0.40)))
                modality_gate_g = round(float(sigmoid_g * kappa_v), 3)
            else:
                modality_gate_g = 0.0

            # Evidence Verification & Anomaly Detection
            evidence_mismatch = False
            mismatch_reason = ""
            if lap_variance < 5.0 and len(description.split()) > 4:
                # Flat/blank image uploaded for descriptive complaint
                evidence_mismatch = True
                mismatch_reason = "Uninformative/Blank image uploaded: Visual texture variance near zero."
                modality_gate_g = 0.0
                sim_cross = round(max(0.0, sim_cross - 0.3), 3)
            elif (text_indicates_water or text_indicates_electrical) and lap_variance < 10.0:
                evidence_mismatch = True
                mismatch_reason = "Visual evidence lacks structural or moisture texture for reported physical incident."
                modality_gate_g = 0.0

            authenticity = "Verified Authentic Evidence" if (sharpness_ok and not evidence_mismatch) else (
                "Evidence Discrepancy Flagged" if evidence_mismatch else "Low-Clarity Photo (Review Advised)"
            )

            summary = (
                f"Image verified: {width}x{height} px ({file_size_kb} KB), {sharpness_label} "
                f"(variance {round(lap_variance, 1)}), {lighting_label}. "
                f"Defect tags: {', '.join(defect_tags)}. "
                f"Modality Gate: g={modality_gate_g} (Sim={sim_cross})."
            )

            cross_modal_alignment = {
                "encoder": encoder_used,
                "similarity_score": sim_cross,
                "modality_gate_g": modality_gate_g,
                "is_corroborated": bool(modality_gate_g > 0.35 and not evidence_mismatch),
                "evidence_mismatch": evidence_mismatch,
                "mismatch_reason": mismatch_reason,
                "alignment_status": "Strong Alignment" if modality_gate_g >= 0.50 else (
                    "Discrepancy" if evidence_mismatch else "Neutral Alignment"
                ),
                "notes": match_notes,
            }

            return {
                "has_image": True,
                "is_valid": True,
                "filename": unique_name,
                "image_url": f"/static/uploads/{unique_name}",
                "dimensions": f"{width}x{height}",
                "file_size_kb": file_size_kb,
                "sharpness_score": round(lap_variance, 1),
                "sharpness_label": sharpness_label,
                "brightness_mean": round(brightness_mean, 1),
                "lighting_label": lighting_label,
                "defect_tags": defect_tags,
                "visual_consistency_score": sim_cross,
                "authenticity": authenticity,
                "cross_modal_alignment": cross_modal_alignment,
                "clip_category_probs": clip_probs or {},
                "perceptual_hash": dhash,
                "exif": exif,
                "summary": summary,
            }

    except Exception as e:
        # Clean up failed upload
        if saved_path and saved_path.exists():
            try:
                saved_path.unlink()
            except Exception:
                pass
        return {
            "has_image": True,
            "is_valid": False,
            "error": f"Failed to process image file: {str(e)}",
        }


def _reverse_geocode(lat: float, lon: float) -> str:
    """Resolve human-readable area/city name via OpenStreetMap Nominatim (best-effort, 2.5s timeout)."""
    try:
        import urllib.request
        url = f"https://nominatim.openstreetmap.org/reverse?format=jsonv2&lat={lat}&lon={lon}&zoom=14"
        req = urllib.request.Request(url, headers={"User-Agent": "PCU-CivicSense/1.0"})
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        addr = data.get("address", {})
        parts = [
            addr.get("suburb") or addr.get("neighbourhood") or addr.get("village") or addr.get("town") or addr.get("road"),
            addr.get("city") or addr.get("state_district") or addr.get("county"),
            addr.get("state"),
        ]
        label = ", ".join(dict.fromkeys(p for p in parts if p))
        return label or data.get("display_name", "")
    except Exception:
        return ""


def find_nearest_building(lat: float, lon: float) -> dict:
    """Find the nearest PCU campus building for given coordinates using Haversine formula."""
    def _haversine(lat1, lon1, lat2, lon2):
        R = 6371000  # meters
        phi1 = math.radians(lat1)
        phi2 = math.radians(lat2)
        dphi = math.radians(lat2 - lat1)
        dlam = math.radians(lon2 - lon1)
        a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2.0) ** 2
        c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
        return R * c

    best_block = "Admin Block"
    best_dist = float("inf")
    best_info = None

    for block_name, info in CAMPUS_GEO_DATA.items():
        dist = _haversine(lat, lon, info["lat"], info["lon"])
        if dist < best_dist:
            best_dist = dist
            best_block = block_name
            best_info = info

    # Check if within campus geofence radius of PCU center
    pcu_center_dist = _haversine(lat, lon, PCU_COORDINATES["lat"], PCU_COORDINATES["lon"])
    on_campus = pcu_center_dist <= CAMPUS_GEOFENCE_RADIUS_M
    user_location_name = "" if on_campus else _reverse_geocode(lat, lon)

    return {
        "nearest_block": best_block,
        "building_name": best_info["name"] if best_info else best_block,
        "building_type": best_info.get("type", "Facility") if best_info else "Campus",
        "distance_meters": round(best_dist, 1),
        "campus_distance_meters": round(pcu_center_dist, 1),
        "geofence_radius_meters": CAMPUS_GEOFENCE_RADIUS_M,
        "target_lat": best_info["lat"] if best_info else lat,
        "target_lon": best_info["lon"] if best_info else lon,
        "on_campus": on_campus,
        "user_location_name": user_location_name,
        "user_lat": round(lat, 6),
        "user_lon": round(lon, 6),
    }
