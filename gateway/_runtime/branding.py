"""Per-product brand assets + FastAPI logo/favicon routes. Imported by every gateway."""
LOGOS = {
 "mig":         {"ac": "#f4b400", "bg": "#0b2545", "letter": "M"},
 "dropradar":   {"ac": "#ff5f57", "bg": "#111111", "letter": "D"},
 "breachwatch": {"ac": "#ef4444", "bg": "#111827", "letter": "B"},
 "edgescope":   {"ac": "#22d3ee", "bg": "#0c4a6e", "letter": "E"},
 "onchainwatch":{"ac": "#f7931a", "bg": "#1c1917", "letter": "O"},
 "registrylens":{"ac": "#0e7a4f", "bg": "#f4faf6", "letter": "R"},
}

def svg_for(key: str) -> str:
    b = LOGOS[key]
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" width="512" height="512" viewBox="0 0 512 512">'
        f'<rect width="512" height="512" rx="96" fill="{b["bg"]}"/>'
        f'<circle cx="256" cy="256" r="150" fill="none" stroke="{b["ac"]}" stroke-width="22"/>'
        f'<text x="256" y="330" font-family="Helvetica,Arial,sans-serif" font-size="190" '
        f'font-weight="700" fill="{b["ac"]}" text-anchor="middle">{b["letter"]}</text></svg>'
    )


def mount_brand_routes(app, key: str) -> None:
    """Adds /logo.svg /logo.png /favicon.ico /apple-touch-icon.png. PIL-optional."""
    from fastapi import Response as _R
    b = LOGOS[key]
    rgb_bg = tuple(int(b["bg"][i:i+2], 16) for i in (1, 3, 5)) + (255,)
    rgb_ac = tuple(int(b["ac"][i:i+2], 16) for i in (1, 3, 5)) + (255,)

    def _png(size: int) -> bytes:
        try:
            import io
            from PIL import Image, ImageDraw, ImageFont
            img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
            d = ImageDraw.Draw(img)
            r = int(size * 0.85); off = (size - r) // 2
            d.rounded_rectangle([off, off, off + r, off + r], radius=size // 6, fill=rgb_bg)
            d.ellipse([size*0.22, size*0.22, size*0.78, size*0.78], outline=rgb_ac, width=max(4, int(size*0.045)))
            try:
                font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", int(size*0.42))
            except Exception:
                font = ImageFont.load_default()
            bb = d.textbbox((0, 0), b["letter"], font=font)
            d.text(((size-(bb[2]-bb[0]))/2-bb[0], (size-(bb[3]-bb[1]))/2-bb[1]), b["letter"], font=font, fill=rgb_ac)
            buf = io.BytesIO(); img.save(buf, "PNG"); return buf.getvalue()
        except Exception:
            return svg_for(key).encode()

    @app.get("/logo.svg", include_in_schema=False)
    def logo_svg() -> _R:
        return _R(content=svg_for(key), media_type="image/svg+xml")

    @app.get("/logo.png", include_in_schema=False)
    def logo_png(size: int = 512) -> _R:
        return _R(content=_png(min(max(int(size), 16), 1024)), media_type="image/png")

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> _R:
        return _R(content=_png(64), media_type="image/png")

    @app.get("/apple-touch-icon.png", include_in_schema=False)
    def touch_icon() -> _R:
        return _R(content=_png(180), media_type="image/png")
