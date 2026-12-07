"""Regenerates the sample .csv/.png/.mp4 files in this folder, used by
../../playwright/chat_load_test.py's --send-csv/--send-photo/--send-video.

Needs Pillow + imageio[ffmpeg] (not in requirements.txt - these are only
needed to regenerate these three small fixture files, not to run the load
test itself, which just uploads whatever bytes are already here):
    ..\\..\\..\\.venv\\Scripts\\python.exe -m pip install Pillow imageio[ffmpeg]

Usage:
    ..\\..\\..\\.venv\\Scripts\\python.exe make_sample_attachments.py
"""

from pathlib import Path

import numpy as np
from PIL import Image
import imageio.v2 as imageio

OUT_DIR = Path(__file__).resolve().parent


def make_csv():
    path = OUT_DIR / "sample_test_data.csv"
    path.write_text(
        "name,email,phone,note\n"
        "Load Test Visitor,loadtest@mailinator.com,099462008,csv attachment test\n",
        encoding="utf-8",
    )
    return path


def make_photo():
    img = Image.new("RGB", (320, 240), color=(30, 120, 200))
    for x in range(0, 320, 20):
        for y in range(0, 240, 20):
            if (x // 20 + y // 20) % 2 == 0:
                img.paste((255, 200, 0), (x, y, x + 20, y + 20))
    path = OUT_DIR / "sample_test_photo.png"
    img.save(path)
    return path


def make_video():
    frames = []
    for i in range(20):
        arr = np.zeros((240, 320, 3), dtype=np.uint8)
        arr[:, :, 0] = (i * 12) % 256
        arr[:, :, 1] = 120
        arr[:, :, 2] = 200
        frames.append(arr)
    path = OUT_DIR / "sample_test_video.mp4"
    imageio.mimwrite(str(path), frames, fps=10, macro_block_size=None)
    return path


if __name__ == "__main__":
    for path in (make_csv(), make_photo(), make_video()):
        print(f"{path} ({path.stat().st_size} bytes)")
