"""Write detection boxes alongside the full LabelMe contours in a fresh review package."""

import math
from pathlib import Path
from typing import Any


def write_yolo_review(folder: Path, image_name: str, document: dict[str, Any]) -> None:
    """Write one outer box per contour. The caller owns and publishes the staging folder."""
    if not image_name or Path(image_name).name != image_name or image_name != document["imagePath"]:
        raise ValueError("Review image must match its LabelMe document")
    width, height = document["imageWidth"], document["imageHeight"]
    if any(type(value) is not int or value <= 0 for value in (width, height)):
        raise ValueError("Invalid review image dimensions")
    classes: dict[str, int] = {}
    rows = []
    for shape in document["shapes"]:
        label = shape["label"]
        if not isinstance(label, str) or not label.strip() or label != label.strip() or not label.isprintable():
            raise ValueError("Invalid review class name")
        points = shape["points"]
        if shape["shape_type"] != "polygon" or len(points) < 3:
            raise ValueError("Expected a segmentation contour")
        xs, ys = zip(*points, strict=True)
        if not all(math.isfinite(x) and 0 <= x <= width for x in xs) or not all(
            math.isfinite(y) and 0 <= y <= height for y in ys
        ):
            raise ValueError("Contour is outside the review image")
        left, right = min(xs), max(xs)
        top, bottom = min(ys), max(ys)
        if left >= right or top >= bottom:
            raise ValueError("Contour has no area")
        box = ((left + right) / (2 * width), (top + bottom) / (2 * height),
               (right - left) / width, (bottom - top) / height)
        class_id = classes.setdefault(label, len(classes))
        rows.append(" ".join([str(class_id), *(format(value, ".10g") for value in box)]))

    labels = folder / "labels"
    labels.mkdir()
    (labels / (Path(image_name).stem + ".txt")).write_text(
        "".join(row + "\n" for row in rows), encoding="utf-8"
    )
    (folder / "classes.txt").write_text("".join(label + "\n" for label in classes), encoding="utf-8")
