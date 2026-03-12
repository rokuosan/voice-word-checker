#!/usr/bin/env python3
"""Count grouped keywords from a YouTube live stream in real time."""

from __future__ import annotations

import argparse
import signal
import subprocess
import shutil
import time
import unicodedata
import re
from datetime import datetime, timezone
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional

import numpy as np
from faster_whisper import WhisperModel
import yt_dlp
import yaml


@dataclass
class TargetWordGroup:
    name: str
    aliases: List[str]


def normalize_text(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    text = text.lower()
    text = re.sub(r'[\s、。，．,.!!?！？()\\[\\]{}"・、。・]', "", text)
    return text


def normalize_aliases(terms: Iterable[str]) -> List[str]:
    normalized: List[str] = []
    seen = set()
    for t in terms:
        if not isinstance(t, str):
            continue
        n = normalize_text(t)
        if n and n not in seen:
            normalized.append(n)
            seen.add(n)
    return normalized


def count_occurrences(text: str, term: str) -> int:
    if not text or not term:
        return 0
    count = 0
    idx = 0
    step = max(1, len(term))
    while True:
        idx = text.find(term, idx)
        if idx == -1:
            break
        count += 1
        idx += step
    return count


def find_alias_spans(text: str, alias: str) -> List[tuple[int, int]]:
    if not text or not alias:
        return []

    spans: List[tuple[int, int]] = []
    idx = 0
    step = max(1, len(alias))
    while True:
        idx = text.find(alias, idx)
        if idx == -1:
            break
        spans.append((idx, idx + len(alias)))
        idx += step
    return spans


def merge_spans(spans: List[tuple[int, int]]) -> List[tuple[int, int]]:
    if not spans:
        return []

    # prefer longer matches when ranges overlap
    sorted_spans = sorted(spans, key=lambda x: (-(x[1] - x[0]), x[0]))
    selected: List[tuple[int, int]] = []
    for start, end in sorted_spans:
        if any(start < existing_end and end > existing_start for existing_start, existing_end in selected):
            continue
        selected.append((start, end))
    return sorted(selected, key=lambda x: x[0])


def count_new_matches(text_window: str, aliases: List[str], carry_len: int) -> int:
    spans: List[tuple[int, int]] = []
    for alias in aliases:
        spans.extend(find_alias_spans(text_window, alias))

    merged = merge_spans(spans)
    # count only matches that include new text (end position beyond carry window)
    return sum(1 for _, end in merged if end > carry_len)


def format_hms(seconds: float) -> str:
    return time.strftime("%H:%M:%S", time.gmtime(max(0.0, seconds)))


def parse_epoch_seconds(value: object) -> Optional[float]:
    if value is None:
        return None

    if isinstance(value, (int, float)):
        return float(value)

    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None

        if s.isdigit():
            numeric = float(s)
            if numeric > 10**12:
                return numeric / 1000.0
            return numeric

        s = s.replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None

    return None


def extract_stream_start_epoch(info: Dict) -> Optional[float]:
    candidate_keys = (
        "live_start_time",
        "start_time",
        "release_timestamp",
        "release_time",
        "timestamp",
    )
    for key in candidate_keys:
        value = parse_epoch_seconds(info.get(key))
        if value is not None and value > 0:
            return value
    return None


def load_groups(path: str) -> tuple[List[TargetWordGroup], Dict[str, str]]:
    yaml_path = Path(path)
    if not yaml_path.is_file():
        raise FileNotFoundError(f"group file not found: {path}")

    with yaml_path.open("r", encoding="utf-8") as f:
        loaded = yaml.safe_load(f)

    if loaded is None:
        raise ValueError("group file is empty")

    settings: Dict[str, str] = {}
    if isinstance(loaded, dict) and "groups" in loaded:
        settings = {k: str(v) for k, v in loaded.items() if k != "groups"}
        groups_node = loaded.get("groups")
    else:
        groups_node = loaded

    if isinstance(groups_node, dict):
        raw_groups = list(groups_node.items())
    elif isinstance(groups_node, list):
        raw_groups = []
        for item in groups_node:
            if not isinstance(item, dict):
                raise ValueError("list format requires each item to be a mapping")
            name = item.get("name") or item.get("canonical")
            if not isinstance(name, str) or not name.strip():
                raise ValueError("each group requires a string 'name' or 'canonical'")
            aliases = item.get("aliases", item.get("terms", item.get("words", name)))
            raw_groups.append((name, aliases))
    else:
        raise ValueError("groups must be a mapping or a list")

    groups: List[TargetWordGroup] = []
    for raw_name, raw_aliases in raw_groups:
        if raw_aliases is None:
            alias_values = [raw_name]
        elif isinstance(raw_aliases, str):
            alias_values = [raw_name, raw_aliases]
        elif isinstance(raw_aliases, list):
            alias_values = [raw_name, *raw_aliases]
        else:
            raise ValueError(f"invalid aliases format for '{raw_name}'")

        aliases = normalize_aliases(alias_values)
        if aliases:
            groups.append(TargetWordGroup(name=str(raw_name).strip(), aliases=aliases))

    return groups, settings


def resolve_stream_url(youtube_url: str, js_runtime: str | None = None) -> tuple[str, Optional[float]]:
    ydl_opts = {
        "quiet": True,
        "noprogress": True,
        "format": "bestaudio/best",
    }

    runtimes: Dict[str, Dict[str, str]] = {}
    runtime = (js_runtime or "").strip()

    if runtime:
        if ":" in runtime:
            name, path = runtime.split(":", 1)
            runtimes[name.strip().lower()] = {"path": path.strip()}
        else:
            runtimes[runtime.lower()] = {}
    else:
        node = shutil.which("node")
        deno = shutil.which("deno")
        if node:
            runtimes["node"] = {"path": node}
        elif deno:
            runtimes["deno"] = {"path": deno}

    if runtimes:
        ydl_opts["js_runtimes"] = runtimes

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(youtube_url, download=False)

    if not info:
        raise RuntimeError("Could not parse the given URL with yt-dlp.")

    if "entries" in info and info["entries"]:
        info = info["entries"][0]

    if not info:
        raise RuntimeError("No playable entry found in this URL.")

    stream_start = extract_stream_start_epoch(info)

    if isinstance(info.get("url"), str):
        return info["url"], stream_start

    formats = info.get("formats") or []
    best = None
    best_bitrate = -1

    for fmt in formats:
        if not isinstance(fmt, dict):
            continue
        if fmt.get("acodec") == "none":
            continue
        abr = fmt.get("abr") or fmt.get("tbr") or 0
        if abr > best_bitrate:
            best_bitrate = abr
            best = fmt

    if best and isinstance(best.get("url"), str):
            return best["url"], stream_start

    raise RuntimeError("No audio stream URL found from yt-dlp info.")


def build_ffmpeg_command(stream_url: str, sample_rate: int) -> List[str]:
    return [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "warning",
        "-reconnect",
        "1",
        "-reconnect_streamed",
        "1",
        "-reconnect_delay_max",
        "10",
        "-i",
        stream_url,
        "-vn",
        "-acodec",
        "pcm_s16le",
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "-f",
        "s16le",
        "-",
    ]


def transcribe_chunks(
    stream_url: str,
    model: WhisperModel,
    sample_rate: int,
    chunk_seconds: int,
    language: str,
):
    cmd = build_ffmpeg_command(stream_url, sample_rate)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    chunk_bytes = int(sample_rate * chunk_seconds * 2)
    buffer = b""
    start_time = time.time()

    def _terminate() -> None:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()

    old_handler = signal.getsignal(signal.SIGINT)

    def _interrupt(sig, frame):
        _terminate()
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, _interrupt)

    try:
        while True:
            need = chunk_bytes - len(buffer)
            data = proc.stdout.read(need) if need > 0 else b""
            if not data:
                break

            buffer += data
            if len(buffer) < chunk_bytes:
                continue

            audio = np.frombuffer(buffer[:chunk_bytes], dtype=np.int16).astype(np.float32) / 32768.0
            buffer = buffer[chunk_bytes:]

            transcript_parts = []
            segments, _ = model.transcribe(
                audio,
                language=language,
                beam_size=1,
                best_of=1,
                vad_filter=False,
            )
            for seg in segments:
                if seg.text:
                    transcript_parts.append(seg.text)

            text = " ".join(transcript_parts).strip()
            elapsed = time.time() - start_time
            if text:
                yield text, elapsed
    finally:
        _terminate()
        signal.signal(signal.SIGINT, old_handler)


def build_target_groups(args: argparse.Namespace) -> tuple[Dict[str, List[str]], Optional[Dict[str, str]]]:
    groups: Dict[str, List[str]] = {}

    group_settings: Optional[Dict[str, str]] = None

    if args.groups_file:
        file_groups, file_settings = load_groups(args.groups_file)
        group_settings = file_settings
        for g in file_groups:
            groups[g.name] = g.aliases

    if args.word:
        for word in args.word:
            norm_aliases = normalize_aliases([word])
            if not norm_aliases:
                continue
            groups.setdefault(word.strip(), norm_aliases)

    if not groups:
        raise SystemExit("No target specified. Add --word and/or --groups path.")

    # merge duplicate names and keep unique aliases
    merged: Dict[str, List[str]] = {}
    for name, aliases in groups.items():
        unique_aliases = []
        seen = set()
        for alias in aliases:
            if alias not in seen:
                unique_aliases.append(alias)
                seen.add(alias)
        merged[name] = unique_aliases

    return merged, group_settings


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Count target keywords in real-time from a YouTube live stream."
    )
    parser.add_argument("url", help="YouTube live URL")
    parser.add_argument("--word", "-w", action="append", required=False, help="target word/phrase to count (repeatable)")
    parser.add_argument(
        "--groups",
        "--group-config",
        dest="groups_file",
        help="YAML file that defines canonical names and alias lists to count as one target.",
    )
    parser.add_argument("--model", default=None, help="faster-whisper model name (tiny/base/small/medium/large-v3)")
    parser.add_argument(
        "--js-runtime",
        default=None,
        help="JS runtime for yt-dlp (example: node:/Users/.../node or deno:/Users/.../deno)",
    )
    parser.add_argument("--device", default="cpu", help="whisper device: cpu or cuda")
    parser.add_argument("--lang", default="ja", help="language code (e.g., ja, en)")
    parser.add_argument("--chunk", type=int, default=5, help="transcription chunk size in seconds")
    parser.add_argument("--sample-rate", type=int, default=16000, help="sample rate for ffmpeg output")
    parser.add_argument("--print-transcript", action="store_true", help="print each recognized text chunk")
    args = parser.parse_args()

    target_groups, group_settings = build_target_groups(args)
    model_name = args.model or (group_settings or {}).get("model") or "small"

    print("Resolving stream URL...")
    stream_url, stream_start_ts = resolve_stream_url(args.url, js_runtime=args.js_runtime)

    print("Loading model...")
    print(f"Using model: {model_name}")
    model = WhisperModel(model_name, device=args.device, compute_type="float16" if args.device == "cuda" else "int8")

    max_len = max(len(alias) for aliases in target_groups.values() for alias in aliases)
    carry_len = max(0, max_len - 1)
    carry = ""
    counts: Dict[str, int] = defaultdict(int)

    print("Start listening... Press Ctrl+C to stop.")
    try:
        for text, elapsed in transcribe_chunks(stream_url, model, args.sample_rate, args.chunk, args.lang):
            normalized = normalize_text(text)
            if not normalized:
                continue

            scan_window = carry + normalized
            for name, aliases in target_groups.items():
                delta = count_new_matches(scan_window, aliases, carry_len)
                if delta > 0:
                    counts[name] += delta

            if carry_len > 0:
                carry = scan_window[-carry_len:]
            else:
                carry = ""

            if args.print_transcript:
                local_label = format_hms(elapsed)
                if stream_start_ts is not None:
                    playback = max(0.0, time.time() - stream_start_ts)
                    playback_label = format_hms(playback)
                    label = f"playback={playback_label}, elapsed={local_label}"
                else:
                    label = f"elapsed={local_label}"
                print(f"[{label}] {text}")

            total_display = ", ".join(f"{name}: {counts[name]}" for name in target_groups.keys())
            print(f"COUNT -> {total_display}")
    except KeyboardInterrupt:
        print("\nStopped by user.")

    print("\nFinal counts:")
    for name in target_groups.keys():
        print(f"{name}: {counts[name]}")


if __name__ == "__main__":
    main()
