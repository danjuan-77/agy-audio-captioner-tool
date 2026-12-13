import argparse
import json
import math
import struct
import wave
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate five synthetic tones and an input manifest.")
    parser.add_argument("--output-dir", type=Path, default=Path(__file__).with_name("generated"))
    args = parser.parse_args()
    audio_dir = args.output_dir / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    with (args.output_dir / "input.jsonl").open("w", encoding="utf-8") as manifest:
        for index, frequency in enumerate((220, 330, 440, 550, 660), 1):
            filename = f"tone-{index}.wav"
            samples = (int(6000 * math.sin(2 * math.pi * frequency * t / 16000)) for t in range(16000))
            with wave.open(str(audio_dir / filename), "wb") as wav:
                wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                wav.writeframes(b"".join(struct.pack("<h", sample) for sample in samples))
            row = {
                "id": f"tone-{index}",
                "audio_path": f"audio/{filename}",
                "prompt": "Transcribe audible speech into text, or use an empty string. Describe the sound in an English sentence in caption.",
            }
            manifest.write(json.dumps(row) + "\n")


if __name__ == "__main__":
    main()
