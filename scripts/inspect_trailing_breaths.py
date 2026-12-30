"""Report acoustic candidates in exported single-speaker PCM16 takes without editing them."""

import argparse
import json
import wave
from pathlib import Path

from pandrator.logic.media.trailing_breath import apply_tail, detect_tail


def inspect_take(path: Path, previews: Path | None, index: int) -> dict:
    with wave.open(str(path), "rb") as reader:
        rate, channels = reader.getframerate(), reader.getnchannels()
        if reader.getsampwidth() != 2 or channels not in (1, 2) or not 12000 <= rate <= 192000:
            raise ValueError("Export a mono or stereo 16-bit PCM WAV at 12–192 kHz and retry.")
        start = max(0, reader.getnframes() - 3 * rate)
        reader.setpos(start)
        pcm = reader.readframes(3 * rate)
    bounds = detect_tail(pcm, rate, channels)
    result = {"file": str(path), "sample_rate_hz": rate, "candidate": bounds is not None}
    if bounds:
        result.update(start_frame=start + bounds[0], end_frame=start + bounds[1])
        if previews:
            target = previews / f"{index:04d}-comparison.wav"
            with target.open("xb") as stream, wave.open(stream, "wb") as writer:
                writer.setparams((channels, 2, rate, 0, "NONE", ""))
                writer.writeframes(pcm)
                writer.writeframes(bytes((rate // 2) * channels * 2))
                writer.writeframes(
                    apply_tail(
                        pcm,
                        rate,
                        channels,
                        bounds,
                        ends_at_eof=bounds[1] * channels * 2 == len(pcm),
                    )
                )
            result["comparison"] = str(target)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("takes", type=Path, nargs="+")
    parser.add_argument(
        "--previews", type=Path, help="New directory for original/processed tail pairs"
    )
    args = parser.parse_args()
    try:
        if args.previews:
            args.previews.mkdir(parents=True)
        for index, path in enumerate(args.takes, 1):
            print(json.dumps(inspect_take(path, args.previews, index)))
    except (OSError, EOFError, wave.Error, ValueError) as error:
        parser.error(f"{error}. Check the input WAVs and use a new preview directory.")


if __name__ == "__main__":
    main()
