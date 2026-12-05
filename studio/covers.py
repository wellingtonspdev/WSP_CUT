"""Profile & global default cover manager (manual upload, AI generation, and per-platform variants)."""
import base64
import io
import json
import re
from pathlib import Path

import httpx
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

from . import ai, config, ctx, creators, usage

COVER_W, COVER_H = 1080, 1920
WIDE_W, WIDE_H = 1280, 720
MAX_UPLOAD_BYTES = 15 * 1024 * 1024
AI_IMAGE_MODELS = ("gemini-3.1-flash-image-preview", "gemini-3-pro-image", "gemini-2.5-flash-image")


def _creator_cover_path(cid: str, wide: bool = False) -> Path:
    name = "default-cover-wide.jpg" if wide else "default-cover.jpg"
    return creators.root(cid) / name


def _global_cover_path(wide: bool = False) -> Path:
    name = "default-cover-wide.jpg" if wide else "default-cover.jpg"
    return config.user_dir(ctx.uid()) / name


from functools import lru_cache
import hashlib


def cover_signature(title: str, layout: str = "", part_label: str = "") -> str:
    """Short deterministic signature so already-rendered covers and first-frames are not rebuilt on upload."""
    norm = f"{str(title or '').strip()}|{str(layout or '').strip().lower()}|{str(part_label or '').strip().upper()}"
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:12]


@lru_cache(maxsize=64)
def _load_font(size: int, kind: str = "anton"):
    order = ("Anton-Regular.ttf", "ArchivoBlack-Regular.ttf", "Poppins-ExtraBold.ttf") if kind == "anton" else (
        "Poppins-ExtraBold.ttf", "Anton-Regular.ttf"
    )
    for directory in (config.FONTS_DIR, config.BUNDLE_DIR / "studio" / "fonts"):
        for name in order:
            path = directory / name
            if path.is_file():
                try:
                    return ImageFont.truetype(str(path), size)
                except OSError:
                    continue
    return ImageFont.load_default()


@lru_cache(maxsize=4)
def _cached_hud_template(path_str: str) -> Image.Image:
    with Image.open(path_str) as template:
        return template.convert("RGB")


def _save_cover_pair(im: Image.Image, dest: Path, dest_wide: Path):
    """Save 1080x1920 (9:16) and companion 1280x720 (16:9) JPEG covers atomically."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    rgb = im.convert("RGB")
    vert = ImageOps.fit(rgb, (COVER_W, COVER_H), method=Image.Resampling.LANCZOS)
    tmp = dest.with_suffix(".tmp.jpg")
    vert.save(tmp, format="JPEG", quality=93, optimize=True)
    tmp.replace(dest)

    # Compose 16:9 companion cover: use Model L2 widescreen template when saving vertical Concept C cover
    l2_def = _assets_dir() / "viceloop_long_l2_default.jpg" if "_assets_dir" in globals() else (Path(__file__).resolve().parent / "assets" / "viceloop_long_l2_default.jpg")
    if rgb.width / max(1, rgb.height) >= 1.35:
        wide = ImageOps.fit(rgb, (WIDE_W, WIDE_H), method=Image.Resampling.LANCZOS)
    elif l2_def.is_file():
        with Image.open(l2_def) as wim:
            wide = ImageOps.fit(wim.convert("RGB"), (WIDE_W, WIDE_H), method=Image.Resampling.LANCZOS)
    else:
        bg = ImageOps.fit(rgb, (WIDE_W, WIDE_H), method=Image.Resampling.BILINEAR)
        bg = bg.filter(ImageFilter.GaussianBlur(radius=22))
        bg = ImageEnhance.Brightness(bg).enhance(0.45)
        fg = ImageOps.contain(rgb, (WIDE_W, WIDE_H), method=Image.Resampling.LANCZOS)
        wide = bg.copy()
        wide.paste(fg, ((WIDE_W - fg.width) // 2, (WIDE_H - fg.height) // 2))
    tmp_w = dest_wide.with_suffix(".tmp.jpg")
    wide.save(tmp_w, format="JPEG", quality=92, optimize=True)
    tmp_w.replace(dest_wide)


def save_uploaded_cover(raw_bytes: bytes, cid: str | None = None) -> dict:
    """Validate and store an uploaded image as the creator or global default cover."""
    if not raw_bytes or len(raw_bytes) > MAX_UPLOAD_BYTES:
        raise ValueError("Envie uma imagem válida de até 15 MB (JPG, PNG ou WebP).")
    try:
        with Image.open(io.BytesIO(raw_bytes)) as im:
            im.load()
            im = ImageOps.exif_transpose(im)
            if cid:
                c = creators.get(cid)
                if not c:
                    raise ValueError("Criador não encontrado.")
                d_v, d_w = _creator_cover_path(cid, False), _creator_cover_path(cid, True)
            else:
                d_v, d_w = _global_cover_path(False), _global_cover_path(True)
            _save_cover_pair(im, d_v, d_w)
    except ValueError:
        raise
    except Exception as e:
        raise ValueError("Arquivo de imagem inválido ou corrompido. Use JPG, PNG ou WebP.") from e
    if cid:
        creators.update(cid, {"cover_mode": "custom"})
    else:
        from . import accounts
        accounts.save_settings({"cover_enabled": True})
    ctx.bump()
    return status(cid)


def delete_cover(cid: str | None = None) -> dict:
    if cid:
        if not creators.get(cid):
            raise ValueError("Criador não encontrado.")
        for p in (_creator_cover_path(cid, False), _creator_cover_path(cid, True)):
            p.unlink(missing_ok=True)
        creators.update(cid, {"cover_mode": "clip"})
    else:
        for p in (_global_cover_path(False), _global_cover_path(True)):
            p.unlink(missing_ok=True)
        from . import accounts
        accounts.save_settings({"cover_enabled": False})
    ctx.bump()
    return status(cid)


def cover_file(cid: str | None = None, wide: bool = False) -> Path | None:
    """Resolve the active default cover JPEG path for a creator (or global when cid is None), or None."""
    from . import accounts
    st = accounts.settings()
    g_enabled = bool(st.get("cover_enabled"))

    def _global_path() -> Path | None:
        if not g_enabled:
            return None
        gp = _global_cover_path(wide=wide)
        if not gp.is_file() and wide:
            gp = _global_cover_path(wide=False)
        return gp if gp.is_file() else None

    if cid:
        c = creators.get(cid)
        if not c:
            return _global_path()
        mode = str(c.get("cover_mode") or "global")
        if mode == "off":
            return None
        if mode == "custom":
            p = _creator_cover_path(cid, wide=wide)
            if not p.is_file() and wide:
                p = _creator_cover_path(cid, wide=False)
            return p if p.is_file() else _global_path()
        if mode == "global":
            return _global_path()
        return None
    return _global_path()


def should_inject_first_frame(cid: str | None = None) -> Path | None:
    """Return 9:16 default cover path if it should also be injected as frame 0 of rendered MP4s."""
    if cid:
        c = creators.get(cid)
        if not c or not c.get("cover_first_frame", True):
            return None
        return cover_file(cid, wide=False)
    from . import accounts
    st = accounts.settings()
    if not st.get("cover_first_frame", True):
        return None
    return cover_file(None, wide=False)


def status(cid: str | None = None) -> dict:
    if cid:
        p = _creator_cover_path(cid, False)
        c = creators.get(cid) or {}
        has_own = p.is_file()
        ts = int(p.stat().st_mtime) if has_own else 0
        g_has = _global_cover_path(False).is_file()
        return {
            "has_cover": has_own,
            "url": f"/api/creators/{cid}/cover?v={ts}" if has_own else "",
            "cover_mode": c.get("cover_mode") or "clip",
            "cover_first_frame": bool(c.get("cover_first_frame", True)),
            "has_global": g_has,
        }
    p = _global_cover_path(False)
    has = p.is_file()
    ts = int(p.stat().st_mtime) if has else 0
    from . import accounts
    st = accounts.settings()
    return {
        "has_cover": has,
        "url": f"/api/cover?v={ts}" if has else "",
        "cover_enabled": bool(st.get("cover_enabled")),
        "cover_first_frame": bool(st.get("cover_first_frame", True)),
    }


def _try_gemini_image(prompt: str, ref_bytes: bytes | None = None) -> bytes | None:
    """Attempt Gemini image generation using saved Gemini credentials even if another provider is primary."""
    try:
        cfg = ai._cfg_for("gemini")
        key = str(cfg.get("key") or "").strip()
        if not key:
            return None
        addr = (cfg.get("address") or ai.PROVIDERS["gemini"][1]).rstrip("/")
        parts = [{"text": prompt}]
        if ref_bytes:
            parts.append({"inline_data": {"mimeType": "image/jpeg", "data": base64.b64encode(ref_bytes).decode("ascii")}})
        body = {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"responseModalities": ["IMAGE"]},
        }
        for model in AI_IMAGE_MODELS:
            try:
                r = httpx.post(
                    f"{addr}/{model}:generateContent",
                    json=body,
                    headers={"x-goog-api-key": key},
                    timeout=22.0,
                )
                if r.status_code != 200:
                    continue
                data = r.json()
                cparts = (((data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
                for part in cparts:
                    inline = part.get("inlineData") or part.get("inline_data")
                    if inline and inline.get("data"):
                        raw = base64.b64decode(inline["data"])
                        with Image.open(io.BytesIO(raw)) as im:
                            im.verify()
                        usage.record(800, 1200, "Capa padrão: IA visual")
                        return raw
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        return None
    return None


def _ask_cover_direction(theme: str, creator_name: str, game: str) -> dict:
    """Ask the configured AI text model for high-CTR cover copy & palette."""
    fallback = {
        "badge": (game or "CLIPS").upper()[:18],
        "headline": (theme or creator_name or "VICE CUT AI").upper()[:26],
        "subline": "MELHORES MOMENTOS & CORTES",
        "accent": "#FF2E93",
        "accent2": "#36E2D0",
    }
    if not ai.ready():
        return fallback
    prompt = (
        "You are an expert viral Shorts/TikTok/Reels profile cover designer.\n"
        f"Creator name: {creator_name or 'Geral'}\n"
        f"Game / niche: {game or 'Gaming & Livestreams'}\n"
        f"User theme idea: {theme or 'High-retention viral gaming clips cover'}\n\n"
        "Return a compact JSON object with:\n"
        '- "badge": 1-2 short UPPERCASE words for a top pill (max 18 chars, Portuguese)\n'
        '- "headline": 2-4 punchy UPPERCASE words for center hero text (max 24 chars, Portuguese)\n'
        '- "subline": short tagline (max 34 chars, Portuguese)\n'
        '- "accent": vibrant hex color (#FF2E93, #FFE600, #36E2D0, #FF5522, #7B4DFF)\n'
        '- "accent2": contrasting neon hex color\n'
    )
    try:
        raw, sent, wrote = ai.ask(
            prompt,
            {
                "type": "OBJECT",
                "properties": {
                    "badge": {"type": "STRING"},
                    "headline": {"type": "STRING"},
                    "subline": {"type": "STRING"},
                    "accent": {"type": "STRING"},
                    "accent2": {"type": "STRING"},
                },
                "required": ["badge", "headline", "subline", "accent", "accent2"],
            },
            timeout=15.0,
            purpose="Capa padrão: direção de arte",
        )
        usage.record(sent, wrote, "Capa padrão: direção de arte")
        if isinstance(raw, dict):
            for k in ("badge", "headline", "subline"):
                v = re.sub(r"[\x00-\x1f\x7f]+", " ", str(raw.get(k) or "")).strip()
                if v:
                    fallback[k] = v[: (18 if k == "badge" else 28 if k == "headline" else 38)]
            for k in ("accent", "accent2"):
                hx = str(raw.get(k) or "").strip()
                if re.fullmatch(r"#[0-9a-fA-F]{6}", hx):
                    fallback[k] = hx.upper()
    except Exception:  # noqa: BLE001
        pass
    return fallback


def _hex_rgb(hx: str, default=(255, 46, 147)) -> tuple[int, int, int]:
    hx = str(hx or "").lstrip("#")
    if len(hx) == 6:
        try:
            return int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16)
        except ValueError:
            pass
    return default


def _compose_ai_poster(spec: dict, avatar_path: Path | None, creator_name: str) -> Image.Image:
    """Compose a bold 1080x1920 high-retention profile cover poster with lighting, badge and creator focus."""
    c1 = _hex_rgb(spec.get("accent"), (255, 46, 147))
    c2 = _hex_rgb(spec.get("accent2"), (54, 226, 208))

    # Smooth vertical ambient gradient built as a 1x480 strip and scaled in C (replaces 2M-pixel Python loop)
    strip_h = COVER_H // 4
    strip = Image.new("RGB", (1, strip_h))
    strip.putdata([
        (
            min(255, int(12 + c1[0] * 0.24 * (1 - i / strip_h) + c2[0] * 0.14 * (i / strip_h))),
            min(255, int(8 + c1[1] * 0.16 * (1 - i / strip_h) + c2[1] * 0.18 * (i / strip_h))),
            min(255, int(26 + c1[2] * 0.28 * (1 - i / strip_h) + c2[2] * 0.24 * (i / strip_h))),
        )
        for i in range(strip_h)
    ])
    canvas = strip.resize((COVER_W, COVER_H), Image.Resampling.BILINEAR)

    # Optional creator avatar ambient backdrop + center medallion
    av_img = None
    if avatar_path and avatar_path.is_file():
        try:
            with Image.open(avatar_path) as raw_av:
                av_img = raw_av.convert("RGB")
        except Exception:  # noqa: BLE001
            av_img = None

    if av_img is not None:
        bg_av = ImageOps.fit(av_img, (COVER_W, COVER_H), method=Image.Resampling.BILINEAR)
        bg_av = bg_av.filter(ImageFilter.GaussianBlur(radius=38))
        bg_av = ImageEnhance.Brightness(bg_av).enhance(0.32)
        canvas = Image.blend(canvas, bg_av, 0.55)

    overlay = Image.new("RGBA", (COVER_W, COVER_H), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    # Atmospheric glow pools
    od.ellipse([-140, 180, COVER_W + 140, 1280], fill=(*c1, 46))
    od.ellipse([80, 920, COVER_W + 200, COVER_H - 120], fill=(*c2, 34))
    overlay = overlay.filter(ImageFilter.GaussianBlur(radius=65))
    canvas = Image.alpha_composite(canvas.convert("RGBA"), overlay).convert("RGB")

    draw = ImageDraw.Draw(canvas)
    # Diagonal kinetic slash stripes across background
    for offset in (-260, 0, 260):
        draw.line([(0, 620 + offset), (COVER_W, 240 + offset)], fill=(c1[0] // 3, c1[1] // 3, c1[2] // 3), width=8)

    # Outer sleek neon frame
    draw.rounded_rectangle([32, 32, COVER_W - 32, COVER_H - 32], radius=44, outline=c1, width=6)
    draw.rounded_rectangle([46, 46, COVER_W - 46, COVER_H - 46], radius=34, outline=(255, 255, 255), width=2)

    # Creator circular avatar centerpiece if present, else dynamic geometric VI monogram emblem
    cx, cy, rad = COVER_W // 2, 620, 220
    draw.ellipse([cx - rad - 18, cy - rad - 18, cx + rad + 18, cy + rad + 18], outline=c2, width=10)
    draw.ellipse([cx - rad - 6, cy - rad - 6, cx + rad + 6, cy + rad + 6], outline=c1, width=8)
    if av_img is not None:
        av_fit = ImageOps.fit(av_img, (rad * 2, rad * 2), method=Image.Resampling.LANCZOS)
        mask = Image.new("L", (rad * 2, rad * 2), 0)
        ImageDraw.Draw(mask).ellipse([0, 0, rad * 2, rad * 2], fill=255)
        canvas.paste(av_fit, (cx - rad, cy - rad), mask)
    else:
        draw.ellipse([cx - rad, cy - rad, cx + rad, cy + rad], fill=(18, 13, 38))
        emblem_font = _load_font(210, "anton")
        eb = draw.textbbox((0, 0), "VI", font=emblem_font)
        ew, eh = eb[2] - eb[0], eb[3] - eb[1]
        draw.text((cx - ew // 2, cy - eh // 2 - 22), "VI", font=emblem_font, fill=(255, 255, 255), stroke_width=6, stroke_fill=c1)

    # Top pill badge
    badge = spec.get("badge", "CLIPS").upper()
    bfont = _load_font(44, "poppins")
    bb = draw.textbbox((0, 0), badge, font=bfont)
    bw, bh = bb[2] - bb[0], bb[3] - bb[1]
    bx0, by0 = (COVER_W - bw) // 2 - 42, 200
    draw.rounded_rectangle([bx0, by0, bx0 + bw + 84, by0 + bh + 34], radius=999, fill=c1, outline=(255, 255, 255), width=3)
    draw.text((COVER_W // 2 - bw // 2, by0 + 14), badge, font=bfont, fill=(255, 255, 255))

    # Headline (1-2 centered impactful lines)
    headline = spec.get("headline", "VICE CUT AI").upper()
    words = headline.split()
    lines = [" ".join(words[: len(words) // 2]), " ".join(words[len(words) // 2 :])] if (len(words) >= 3 and len(headline) > 13) else [headline]
    hsize = 132
    hfont = _load_font(hsize, "anton")
    while hsize > 56:
        hfont = _load_font(hsize, "anton")
        if max(draw.textbbox((0, 0), ln, font=hfont, stroke_width=10)[2] for ln in lines) <= COVER_W - 140:
            break
        hsize -= 8

    y = 955
    for i, ln in enumerate(lines):
        lb = draw.textbbox((0, 0), ln, font=hfont, stroke_width=10)
        lw, lh = lb[2] - lb[0], lb[3] - lb[1]
        tx = (COVER_W - lw) // 2
        draw.text((tx + 6, y + 8), ln, font=hfont, fill=(0, 0, 0), stroke_width=10, stroke_fill=(0, 0, 0))
        draw.text((tx, y), ln, font=hfont, fill=(255, 255, 255) if i == 0 else c2, stroke_width=10, stroke_fill=(0, 0, 0))
        y += lh + 32

    # Subline ribbon + footer handle
    sub = spec.get("subline", "MELHORES MOMENTOS").upper()
    sfont = _load_font(38, "poppins")
    sb = draw.textbbox((0, 0), sub, font=sfont)
    sw, sh = sb[2] - sb[0], sb[3] - sb[1]
    sy = y + 36
    draw.rounded_rectangle([(COVER_W - sw) // 2 - 36, sy - 14, (COVER_W + sw) // 2 + 36, sy + sh + 22],
                           radius=18, fill=(14, 10, 28), outline=c2, width=3)
    draw.text(((COVER_W - sw) // 2, sy), sub, font=sfont, fill=(255, 255, 255))

    foot = (creator_name or "VICE CUT AI").upper()
    ffont = _load_font(32, "poppins")
    fb = draw.textbbox((0, 0), foot, font=ffont)
    draw.text(((COVER_W - (fb[2] - fb[0])) // 2, COVER_H - 165), foot, font=ffont, fill=(225, 220, 245))
    return canvas


def generate_ai_cover(prompt: str = "", cid: str | None = None) -> dict:
    """Generate a cohesive 9:16 profile cover via Gemini Image Gen or AI-directed Pillow poster fallback."""
    c = creators.get(cid) if cid else None
    if cid and not c:
        raise ValueError("Criador não encontrado.")
    cname = (c or {}).get("name") or ""
    game = (c or {}).get("game") or ""
    theme = str(prompt or "").strip()[:260] or (
        f"Capa icônica vertical de alto contraste para o canal {cname} ({game or 'gaming e lives'})"
        if cname else "Capa icônica vertical neon cyberpunk para canal de clipes e lives"
    )
    av_path = None
    if c:
        key = creators.platform_key(c.get("channel") or "")
        cand = creators.root(cid) / f"avatar-{key}.img"
        if cand.is_file():
            av_path = cand

    img_prompt = (
        "Create an ultra-crisp vertical 9:16 social media profile cover template (Reels / TikTok / YouTube Shorts) "
        f"with zero watermarks. Theme: {theme}. "
        + (f"Streamer / channel focus: {cname}. " if cname else "")
        + (f"Game / setting: {game}. " if game else "")
        + "High-contrast dark background with vibrant neon magenta and cyan rim lighting, bold centered composition, dramatic depth."
    )
    ai_bytes = _try_gemini_image(img_prompt, ref_bytes=av_path.read_bytes() if av_path else None)
    used_source = "gemini-image"
    if ai_bytes:
        with Image.open(io.BytesIO(ai_bytes)) as im:
            out_img = im.convert("RGB")
    else:
        used_source = "ai-composer"
        spec = _ask_cover_direction(theme, cname, game)
        out_img = _compose_ai_poster(spec, av_path, cname)

    if cid:
        d_v, d_w = _creator_cover_path(cid, False), _creator_cover_path(cid, True)
        _save_cover_pair(out_img, d_v, d_w)
        creators.update(cid, {"cover_mode": "custom"})
    else:
        d_v, d_w = _global_cover_path(False), _global_cover_path(True)
        _save_cover_pair(out_img, d_v, d_w)
        from . import accounts
        accounts.save_settings({"cover_enabled": True})
    ctx.bump()
    return {**status(cid), "source": used_source}


def _assets_dir() -> Path:
    cand = config.BUNDLE_DIR / "studio" / "assets"
    if cand.is_dir():
        return cand
    return Path(__file__).resolve().parent / "assets"


def hud_template_path() -> Path | None:
    p = _assets_dir() / "viceloop_short_hud_template.jpg"
    return p if p.is_file() else None


def long_l2_overlay_path() -> Path | None:
    p = _assets_dir() / "viceloop_long_l2_overlay.png"
    return p if p.is_file() else None


def ensure_long_clip_cover(job: dict, clip: dict, mp4_path: Path, title: str = "") -> Path | None:
    """Build or update a 16:9 Long video's Model L2 (1280x720) thumbnail from its MP4 right before upload."""
    from . import thumbs

    mp4 = Path(mp4_path)
    if not mp4.is_file():
        return None
    jdir = Path(job["dir"]) / "clips" if (job and job.get("dir")) else mp4.parent
    jdir.mkdir(parents=True, exist_ok=True)
    stem = Path(str(clip.get("file") or mp4.name)).stem
    fname = stem + "_l2.jpg"
    out_jpg = jdir / fname
    eff_title = title or clip.get("title") or clip.get("hook") or "GTA VI"
    want_sig = cover_signature(eff_title, "long")
    if isinstance(clip, dict) and clip.get("long_cover_sig") == want_sig:
        if out_jpg.is_file():
            return out_jpg
        rendered_jpg = jdir / (stem + ".jpg")
        if rendered_jpg.is_file():
            return rendered_jpg

    dur = max(10.0, float(clip.get("end", 600)) - float(clip.get("start", 0)))
    peak_t = clip.get("peak_t")
    start_t = float(clip.get("start", 0))
    if peak_t is not None and start_t <= float(peak_t) <= float(clip.get("end", 600)):
        rel_t = float(peak_t) - start_t
    else:
        rel_t = dur * 0.35
    ss = min(max(5.0 if dur > 15.0 else 1.0, rel_t), max(1.0, dur - 2.0))
    try:
        thumbs.generate(
            mp4,
            out_jpg,
            peak_t=ss,
            text=eff_title,
            facecam=clip.get("face"),
            mode="local",
            collage=True,
        )
        if out_jpg.is_file():
            if isinstance(clip, dict):
                clip["long_cover_sig"] = want_sig
            return out_jpg
        return None
    except Exception:  # noqa: BLE001
        return out_jpg if out_jpg.is_file() else None


def _compact_long_hook_text(text: str) -> str:
    """Distill a clip title into a punchy 2-5 word uppercase hook for the Model L2 widescreen plate."""
    raw = re.sub(r"[\x00-\x1f\x7f]+", " ", str(text or "")).strip()
    raw = re.sub(r"^(?:GTA\s*(?:6|VI)\s*[:\-–—]\s*)", "", raw, flags=re.I).strip()
    raw = re.sub(r"\s*[\(\[]?\s*parte\s+\d+(?:\s*/\s*\d+)?\s*[\)\]]?", "", raw, flags=re.I).strip()
    is_q = "?" in raw
    first_clause = re.split(r"[!?.–—:|]", raw)[0].strip() or raw
    first_clause = re.sub(r"^(?:o|a|os|as|um|uma)\s+", "", first_clause, flags=re.I).strip()
    words = [w for w in re.split(r"\s+", first_clause) if w]
    if not words:
        return "VICE CITY!"
    take = 4
    if len(words) > 4 and words[3].upper() in ("GTA", "VICE") and words[4].upper().rstrip("!?.,") in ("6", "VI", "CITY"):
        take = 5
    picked = words[:take]
    dangling = {"do", "da", "de", "dos", "das", "no", "na", "nos", "nas", "em", "com", "para", "por", "que", "e", "é", "ao", "à"}
    while len(picked) > 2 and picked[-1].lower().rstrip(".,;:!?") in dangling:
        if len(words) > len(picked):
            picked.append(words[len(picked)])
            break
        picked.pop()
    out = " ".join(picked).upper().rstrip(".,;:!?")
    return f"{out}?" if is_q else f"{out}!"


def short_hook_text(text: str) -> str:
    """Put the subject and its payoff on two lines without chopping off the title."""
    raw = re.sub(r"[\x00-\x09\x0b-\x1f\x7f]+", " ", str(text or "")).strip()
    raw = re.sub(r"^GTA\s*(?:6|VI)\s*[:\-–—]\s*", "", raw, flags=re.I)
    raw = re.sub(r"\s*[\[(]?\bparte\s+\d+(?:\s*/\s*\d+)?\s*[\])]?\s*$", "", raw, flags=re.I)
    intro = re.match(
        r"^(?:(?:o|a|um|uma)\s+)?"
        r"(?:(?:streamer|jogadora?|criadora?)\s+(?:descobr(?:e|iu)|encontr(?:a|ou))"
        r"|descobrindo|encontrando)(?:\s*[:–—-]\s*|\s+|$)(?:que\s+)?",
        raw, flags=re.I,
    )
    if intro:
        raw = raw[intro.end():]
    raw = re.sub(r"^(?:o|a|os|as|um|uma)\s+", "", raw, flags=re.I).strip()
    if not raw or not any(char.isalnum() for char in raw):
        return "VICE CITY\nGTA VI!"

    def finish(subject: str, payoff: str) -> str:
        def _trim_clause(s: str, max_words: int = 4) -> str:
            w = s.split()
            if len(w) <= max_words:
                return s
            take = max_words
            if len(w) > take and w[take - 1].upper() in ("GTA", "VICE") and w[take].upper().rstrip("!?.,") in ("6", "VI", "CITY"):
                take += 1
            picked = w[:take]
            dangling = {"a", "as", "o", "os", "de", "do", "da", "dos", "das", "no", "na", "em", "e", "é", "que", "com", "por", "para", "um", "uma", "ao", "à", "mais", "muito", "bem", "tão", "tao"}
            while len(picked) > 2 and picked[-1].lower().rstrip(".,;:!?") in dangling:
                picked.pop()
            return " ".join(picked)
        s_clean = _trim_clause(subject.rstrip(" ,;:!?"), 4)
        p_clean = _trim_clause(payoff.rstrip(" .,;:!?"), 4)
        punctuation = "?" if ("?" in payoff or raw.rstrip().endswith("?")) else "!"
        return f"{s_clean.upper()}\n{p_clean.upper()}{punctuation}"

    # When title has multiple sentences ("Frase 1! Frase 2!"), keep the first sentence if it already has >= 4 words
    clauses = [c.strip() for c in re.split(r"[!?.]+", raw) if any(ch.isalnum() for ch in c)]
    if len(clauses) >= 2 and len(clauses[0].split()) >= 4:
        raw = clauses[0] + ("?" if "?" in raw else "!")

    parts = re.split(r"\s*(?:\n+|[|:;]|\s+[–—-]\s+)\s*", raw, maxsplit=1)
    if len(parts) == 2 and all(any(char.isalnum() for char in part) for part in parts):
        return finish(" ".join(parts[0].split()), " ".join(parts[1].split()))

    raw = " ".join(raw.split())
    boundary = re.search(
        r"\s+(?=(?:que|quando|onde|é|são|foi|foram|virou|mudou|apareceu|revelou|"
        r"descobert[oa]s?|encontrad[oa]s?|revelad[oa]s?|vazad[oa]s?)\b)",
        raw, re.I,
    )
    if boundary:
        return finish(raw[:boundary.start()], raw[boundary.end():])

    game = re.search(r"\s+(?=(?:n[oa]s?|em)\s+(?:GTA\s*(?:6|VI)|Vice\s+City)\b)", raw, re.I)
    if game:
        payoff = raw[game.end():]
        return finish(raw[:game.start()], f"Descoberta {payoff}" if intro else payoff)

    if intro:
        return finish(raw, "A descoberta")

    words = raw.split()
    if len(words) == 1 or re.fullmatch(r"(?:GTA\s*(?:6|VI)|Vice City)[!?]?", raw, re.I):
        companion = "VICE CITY" if raw.upper().startswith("GTA") else "GTA VI"
        return finish(raw, companion)

    connectives = {"a", "as", "o", "os", "de", "do", "da", "dos", "das", "no", "na", "em",
                   "e", "é", "que", "com", "por", "para", "um", "uma", "gta", "vice"}
    raw_words = [word.lower().strip(".,;:!?") for word in words]
    split_at = min(
        range(1, len(words)),
        key=lambda i: (
            (raw_words[i - 1] in connectives),
            abs(len(" ".join(words[:i])) - len(" ".join(words[i:]))),
        ),
    )
    return finish(" ".join(words[:split_at]), " ".join(words[split_at:]))


WIN_X0, WIN_Y0, WIN_X1, WIN_Y1 = 52, 448, 1028, 1245
SHORT_PIP = (635, 470, 1005, 700)
SHORT_HOOK = (96, 1290, 984, 1510)
SHORT_CYAN = (54, 226, 208)
SHORT_INK = (5, 4, 12)


def _paste_short_game(cover: Image.Image, game: Image.Image) -> None:
    size = (WIN_X1 - WIN_X0, WIN_Y1 - WIN_Y0)
    game = ImageOps.fit(game, size, method=Image.Resampling.LANCZOS)
    game = ImageEnhance.Contrast(game).enhance(1.18)
    game = ImageEnhance.Color(game).enhance(1.22)
    game = ImageEnhance.Sharpness(game).enhance(1.16)
    mask = Image.new("L", size)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), radius=11, fill=255)
    cover.paste(game, (WIN_X0, WIN_Y0), mask)


def _draw_short_window(cover: Image.Image) -> None:
    ImageDraw.Draw(cover).rounded_rectangle(
        (WIN_X0, WIN_Y0, WIN_X1 - 1, WIN_Y1 - 1), radius=11, outline=SHORT_CYAN, width=4,
    )


def _paste_short_facecam(cover: Image.Image, cam: Image.Image) -> None:
    x0, y0, x1, y1 = SHORT_PIP
    size = (x1 - x0, y1 - y0)
    inset = (size[0] - 8, size[1] - 8)
    tile = ImageOps.fit(cam, size, method=Image.Resampling.BILINEAR).filter(ImageFilter.GaussianBlur(18))
    tile = ImageEnhance.Brightness(tile).enhance(0.36)
    portrait = ImageOps.contain(cam, inset, method=Image.Resampling.LANCZOS)
    tile.paste(portrait, ((size[0] - portrait.width) // 2, (size[1] - portrait.height) // 2))
    local_box = (0, 0, size[0] - 1, size[1] - 1)
    ImageDraw.Draw(tile).rounded_rectangle(local_box, radius=10, outline=SHORT_CYAN, width=4)
    mask = Image.new("L", size)
    ImageDraw.Draw(mask).rounded_rectangle(local_box, radius=10, fill=255)
    cover.paste(tile, (x0, y0), mask)


def _draw_short_hook(cover: Image.Image, title: str) -> None:
    x0, y0, x1, y1 = SHORT_HOOK
    lines = short_hook_text(title).splitlines()
    draw = ImageDraw.Draw(cover)
    draw.rectangle((x0, y0, x1 - 1, y1 - 1), fill=SHORT_INK)
    gap = 16
    width = x1 - x0 - 44
    height = y1 - y0 - 26

    lo_s, hi_s = 12, 112
    best = (12, _load_font(12, "anton"), 1, [], [0], [0])
    while lo_s <= hi_s:
        mid = ((lo_s + hi_s) // 2) & ~1
        mid = max(12, mid)
        f_try = _load_font(mid, "anton")
        st_try = max(1, round(mid / 20))
        b_try = [draw.textbbox((0, 0), line, font=f_try, stroke_width=st_try) for line in lines]
        w_try = [right - left for left, _, right, _ in b_try]
        h_try = [bottom - top for _, top, _, bottom in b_try]
        if max(w_try) <= width and sum(h_try) + gap <= height:
            best = (mid, f_try, st_try, b_try, w_try, h_try)
            lo_s = mid + 2
        else:
            hi_s = mid - 2
    _, font, stroke, boxes, widths, heights = best
    if not boxes:
        font = _load_font(12, "anton")
        stroke = 1
        boxes = [draw.textbbox((0, 0), line, font=font, stroke_width=stroke) for line in lines]
        widths = [right - left for left, _, right, _ in boxes]
        heights = [bottom - top for _, top, _, bottom in boxes]

    y = y0 + (y1 - y0 - sum(heights) - gap) // 2
    for line, bounds, w, h, color in zip(lines, boxes, widths, heights, ("#FFFFFF", "#FFE600")):
        x = x0 + (x1 - x0 - w) // 2
        draw.text((x - bounds[0], y - bounds[1]), line, font=font, fill=color,
                  stroke_width=stroke, stroke_fill=(0, 0, 0))
        y += h + gap


_PART_BADGE_RE = re.compile(r"[\[(]?\bpart(?:e)?\s+(\d+)(?:\s*/\s*(\d+))?\s*[\])]?", re.I)


def _extract_part_label(title: str = "", part_index: int | None = None, series_total: int | None = None) -> str:
    if part_index and int(part_index) > 0:
        if series_total and int(series_total) >= int(part_index):
            return f"PARTE {int(part_index)}/{int(series_total)}"
        return f"PARTE {int(part_index)}"
    m = _PART_BADGE_RE.search(str(title or ""))
    if m:
        num, tot = m.group(1), m.group(2)
        return f"PARTE {num}/{tot}" if tot else f"PARTE {num}"
    return ""


def _draw_short_part_badge(cover: Image.Image, label: str) -> None:
    """Draw a high-contrast grid-safe 'PARTE X/N' pill in the top-left of the gameplay window."""
    txt = str(label or "").strip().upper()
    if not txt:
        return
    font = _load_font(42, "anton")
    probe = ImageDraw.Draw(cover)
    stroke = 2
    bbox = probe.textbbox((0, 0), txt, font=font, stroke_width=stroke)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    pad_x, pad_y = 22, 12
    x0, y0 = WIN_X0 + 20, WIN_Y0 + 22
    w, h = tw + pad_x * 2, th + pad_y * 2
    # Keep clear of the top-right facecam PiP (x=635)
    if x0 + w > SHORT_PIP[0] - 18:
        font = _load_font(34, "anton")
        bbox = probe.textbbox((0, 0), txt, font=font, stroke_width=stroke)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        w, h = tw + pad_x * 2, th + pad_y * 2
    pill = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    pd = ImageDraw.Draw(pill)
    pd.rounded_rectangle((0, 0, w - 1, h - 1), radius=12, fill=(5, 4, 12, 232), outline=(255, 230, 0, 255), width=4)
    tx = (w - tw) // 2 - bbox[0]
    ty = (h - th) // 2 - bbox[1]
    pd.text((tx, ty), txt, font=font, fill=(255, 230, 0, 255), stroke_width=stroke, stroke_fill=(0, 0, 0, 255))
    cover.paste(pill, (x0, y0), pill)


def compose_short_cover(
    frame_path: Path | None = None,
    out_jpg: Path | None = None,
    title: str = "",
    layout: str = "",
    facecam: list | None = None,
    split_ratio: int = 45,
    part_label: str = "",
) -> Image.Image:
    """Compose the 1080x1920 Concept C cover with a fixed HUD, gameplay, optional series badge and two-line hook."""
    tpl = hud_template_path()
    if tpl is not None:
        comp = _cached_hud_template(str(tpl)).copy()
    else:
        comp = _compose_ai_poster({"badge": "GTA VI", "headline": "", "subline": "VICELOOP · GTA VI"}, None, "VICELOOP")

    if frame_path and Path(frame_path).is_file():
        try:
            with Image.open(frame_path) as frame:
                source = frame.convert("RGB")
        except OSError:
            source = None

        if source is not None:
            fw, fh = source.size
            lay = str(layout or "").lower()
            cam = None
            game = source
            if facecam is not None and len(facecam) == 4:
                try:
                    x, y, w, h = (round(float(value)) for value in facecam)
                    box = (max(0, x), max(0, y), min(fw, x + w), min(fh, y + h))
                    if box[2] - box[0] > 16 and box[3] - box[1] > 16:
                        cam = source.crop(box)
                except (TypeError, ValueError, OverflowError):
                    pass
            elif fh > fw and lay in ("split_top", "split_bottom"):
                from .render import H, split_heights

                cam_h, game_h = split_heights(split_ratio)
                seam = round(fh * (cam_h if lay == "split_top" else game_h) / H)
                if 0 < seam < fh:
                    upper = source.crop((0, 0, fw, seam))
                    lower = source.crop((0, seam, fw, fh))
                    cam, game = (upper, lower) if lay == "split_top" else (lower, upper)
            elif fh > fw and fh >= 4:
                # Rendered non-split clips can carry subtitles outside the middle gameplay band.
                game = source.crop((0, int(fh * 0.33), fw, int(fh * 0.67)))

            _paste_short_game(comp, game)
            if cam is not None:
                _paste_short_facecam(comp, cam)

    _draw_short_window(comp)
    badge = part_label or _extract_part_label(title)
    if badge:
        _draw_short_part_badge(comp, badge)
    _draw_short_hook(comp, title)

    if out_jpg:
        from tempfile import NamedTemporaryFile

        out_p = Path(out_jpg)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=out_p.parent, suffix=".tmp.jpg", delete=False) as handle:
            tmp = Path(handle.name)
        try:
            comp.save(tmp, format="JPEG", quality=93, optimize=True, subsampling=0)
            tmp.replace(out_p)
        finally:
            tmp.unlink(missing_ok=True)
    return comp


def ensure_short_clip_cover(job: dict, clip: dict, mp4_path: Path, title: str = "") -> Path | None:
    """Build or update a clip's 9:16 Concept C cover JPEG from its MP4 right before upload."""
    import tempfile
    from .media import run

    mp4 = Path(mp4_path)
    if not mp4.is_file():
        return None
    jdir = Path(job["dir"]) / "clips" if (job and job.get("dir")) else mp4.parent
    jdir.mkdir(parents=True, exist_ok=True)
    base_stem = re.sub(r"_ccff$", "", Path(str(clip.get("file") or mp4.name)).stem)
    fname = base_stem + ".jpg"
    out_jpg = jdir / fname
    eff_title = title or clip.get("title") or clip.get("hook") or "Clip"
    eff_layout = str(clip.get("layout") or "split_top")
    part_label = _extract_part_label(
        eff_title,
        clip.get("part_index"),
        clip.get("series_total"),
    )
    want_sig = cover_signature(eff_title, eff_layout, part_label)
    if out_jpg.is_file() and isinstance(clip, dict) and clip.get("cover_sig") == want_sig:
        return out_jpg

    dur = max(1.0, float(clip.get("end", 30)) - float(clip.get("start", 0)))
    peak_t = clip.get("peak_t")
    start_t = float(clip.get("start", 0))
    if peak_t is not None and start_t <= float(peak_t) <= float(clip.get("end", 30)):
        rel_t = float(peak_t) - start_t
    else:
        rel_t = dur * 0.42
    # Stay past t=3.2s when possible so any initial hook title card in the rendered MP4 has already faded
    ss = min(max(3.2 if dur > 5.0 else 1.0, rel_t), max(0.5, dur - 0.8))

    try:
        with tempfile.TemporaryDirectory(prefix="pc-short-cover-") as work:
            tmp_frame = Path(work) / "frame.jpg"
            run(["ffmpeg", "-y", "-v", "error", "-ss", f"{ss:.2f}", "-i", str(mp4), "-frames:v", "1", "-strict", "unofficial", "-q:v", "2", str(tmp_frame)])
            compose_short_cover(
                frame_path=tmp_frame if tmp_frame.is_file() else None,
                out_jpg=out_jpg,
                title=eff_title,
                layout=eff_layout,
                split_ratio=clip.get("split_ratio", 45),
                part_label=part_label,
            )
            if out_jpg.is_file():
                if isinstance(clip, dict):
                    if clip.get("cover_sig") and clip.get("cover_sig") != want_sig:
                        clip["concept_c_ff"] = False
                    clip["cover_sig"] = want_sig
                if mp4.parent != out_jpg.parent:
                    try:
                        import shutil
                        shutil.copyfile(str(out_jpg), str(mp4.parent / out_jpg.name))
                    except OSError:
                        pass
        return out_jpg if out_jpg.is_file() else None
    except Exception:  # noqa: BLE001
        return out_jpg if out_jpg.is_file() else None


def ensure_short_first_frame_mp4(mp4_path: Path, cover_jpg: Path | None, clip: dict | None = None, title: str = "") -> Path:
    """Ensure the 9:16 MP4 starts with 0.25s of its Concept C cover so TikTok displays it on the profile grid."""
    from .media import run

    mp4 = Path(mp4_path)
    if not mp4.is_file() or not cover_jpg or not Path(cover_jpg).is_file():
        return mp4
    want_sig = ""
    if isinstance(clip, dict):
        eff_title = title or clip.get("title") or clip.get("hook") or ""
        if eff_title:
            part_label = _extract_part_label(eff_title, clip.get("part_index"), clip.get("series_total"))
            want_sig = cover_signature(eff_title, str(clip.get("layout") or "split_top"), part_label)
        sig_ok = (not want_sig) or (not clip.get("cover_sig")) or (clip.get("cover_sig") == want_sig)
        if clip.get("concept_c_ff") and sig_ok:
            return mp4
    stamped = mp4.with_name(f"{mp4.stem}_ccff.mp4")
    if stamped.is_file() and stamped.stat().st_size > 10000 and (not want_sig or (isinstance(clip, dict) and clip.get("cover_sig") == want_sig)):
        return stamped
    fc = (
        f"[1:v]fps={config.OUT_FPS},scale={COVER_W}:{COVER_H}:force_original_aspect_ratio=increase,"
        f"crop={COVER_W}:{COVER_H},setsar=1[vc];"
        "[2:a]aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo[ac];"
        f"[0:v]scale={COVER_W}:{COVER_H},setsar=1[vm];"
        "[0:a:0]aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo[am];"
        "[vc][ac][vm][am]concat=n=2:v=1:a=1[v][a]"
    )
    try:
        from . import perf
        ff_threads = int(perf.current().get("ffmpeg_threads") or 0)
        th_args = ["-threads", str(ff_threads)] if ff_threads > 0 else []
        run([
            "ffmpeg", "-y", "-v", "error",
            "-i", str(mp4),
            "-loop", "1", "-framerate", str(config.OUT_FPS), "-t", "0.25", "-i", str(cover_jpg),
            "-f", "lavfi", "-t", "0.25", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
            "-filter_complex", fc, "-map", "[v]", "-map", "[a]",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20", "-pix_fmt", "yuv420p", *th_args,
            "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-movflags", "+faststart",
            str(stamped),
        ])
        if stamped.is_file() and stamped.stat().st_size > 10000:
            if isinstance(clip, dict):
                clip["concept_c_ff"] = True
                if want_sig:
                    clip["cover_sig"] = want_sig
            return stamped
    except Exception:  # noqa: BLE001
        stamped.unlink(missing_ok=True)
    return mp4
