import io
import sys
from pathlib import Path

def main():
    if len(sys.argv) < 3:
        sys.exit(2)
    src = Path(sys.argv[1])
    dst = Path(sys.argv[2])
    w = int(sys.argv[3]) if len(sys.argv) > 3 and sys.argv[3] else None
    h = int(sys.argv[4]) if len(sys.argv) > 4 and sys.argv[4] else None
    zoom = float(sys.argv[5]) if len(sys.argv) > 5 and sys.argv[5] else None
    bg_col = sys.argv[6] if len(sys.argv) > 6 and sys.argv[6] else None

    import resvg_py
    from PIL import Image

    kw = {}
    if w is not None:
        kw["width"] = w
    if h is not None:
        kw["height"] = h
    if zoom is not None:
        kw["zoom"] = zoom

    try:
        png_bytes = resvg_py.svg_to_bytes(svg_path=str(src), **kw)
    except Exception as e:
        if "invalid size" in str(e).lower() and not kw:
            png_bytes = resvg_py.svg_to_bytes(svg_path=str(src), width=1024)
        else:
            raise

    im = Image.open(io.BytesIO(png_bytes)).convert("RGBA")
    if not kw and max(im.size) < 1024:
        scale = max(1, int(round(1024 / max(1, max(im.size)))))
        if scale > 1:
            png_bytes = resvg_py.svg_to_bytes(svg_path=str(src), zoom=float(scale))
            im = Image.open(io.BytesIO(png_bytes)).convert("RGBA")

    if bg_col or dst.suffix.lower() in {".jpg", ".jpeg", ".bmp"}:
        bg = Image.new("RGBA", im.size, bg_col if bg_col else (255, 255, 255, 255))
        im = Image.alpha_composite(bg, im).convert("RGB")

    dst.parent.mkdir(parents=True, exist_ok=True)
    im.save(dst)
    print(f"{im.size[0]}x{im.size[1]}")

if __name__ == "__main__":
    main()