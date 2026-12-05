"""Render the original Marketplace brand icon (requires Pillow)."""

from pathlib import Path

from PIL import Image, ImageDraw

image = Image.new("RGBA", (512, 512))
draw = ImageDraw.Draw(image)
draw.rounded_rectangle((0, 0, 511, 511), radius=110, fill="#163342")
draw.rounded_rectangle((79, 153, 403, 359), radius=44, outline="#effaf7", width=20)
draw.rounded_rectangle((408, 211, 433, 301), radius=10, fill="#effaf7")
draw.polygon(
    ((270, 180), (191, 266), (239, 266), (221, 333), (310, 241), (257, 241)),
    fill="#80e3af",
)
brand = Path("custom_components/grid_optimizer/brand")
brand.mkdir(exist_ok=True)
image.save(brand / "icon@2x.png", optimize=True)
image.resize((256, 256), Image.Resampling.LANCZOS).save(
    brand / "icon.png", optimize=True
)
