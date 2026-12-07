"""Maps source build plate types to the CC2 plates owned by the user:
- Textured PEI Plate (stock CC2)
- Cool Plate (SuperTack / PLA plate)
- Smooth PEI Plate / High Temp Plate
"""


def map_bed_type(source_bed: str) -> str:
    s = (source_bed or "").strip().lower()
    if not s:
        return "Textured PEI Plate"
    if "cool" in s or "supertack" in s or "low temp" in s or "cold" in s:
        return "Cool Plate"
    if "smooth" in s or "high temp" in s or "high-temp" in s or "hot" in s or "eng" in s:
        return "High Temp Plate"
    if "textured" in s or "pei" in s:
        return "Textured PEI Plate"
    return "Textured PEI Plate"
