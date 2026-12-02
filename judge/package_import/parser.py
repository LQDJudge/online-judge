"""Parse prepared agent files into the existing Import-page field inventory."""

import json
import logging
import os
import re

logger = logging.getLogger(__name__)


def parse_summary(save_dir):
    """
    Parse summary.json from the saved files directory.

    Returns:
        Parsed dict or None if summary.json not found/invalid.
    """
    summary_path = os.path.join(save_dir, "summary.json")
    if not os.path.exists(summary_path):
        logger.warning("summary.json not found in %s", save_dir)
        return None

    try:
        with open(summary_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, IOError) as e:
        logger.error("Failed to parse summary.json: %s", e)
        return None


def extract_summary_from_text(raw_text):
    """
    Fallback: extract summary JSON from a text response.
    Used when summary.json is not returned as a file attachment.

    Args:
        raw_text: The full raw streaming text from the agent

    Returns:
        Parsed dict or None
    """
    # Strategy 1: Find ```json ... ``` blocks
    json_blocks = re.findall(r"```json\s*\n(.*?)```", raw_text, re.DOTALL)
    if json_blocks:
        for block in reversed(json_blocks):
            try:
                return json.loads(block.strip())
            except json.JSONDecodeError:
                continue

    # Strategy 2: Find the last valid JSON object (limited search)
    last_brace = raw_text.rfind("}")
    if last_brace >= 0:
        search_start = max(last_brace - 50000, 0)  # Search at most 50KB back
        # Find only the opening braces (not every char)
        for start in range(last_brace, search_start, -1):
            if raw_text[start] == "{":
                try:
                    return json.loads(raw_text[start : last_brace + 1])
                except json.JSONDecodeError:
                    continue
                break  # Only try first few matches to avoid O(n²)

    return None


def get_import_result(save_dir, saved_files, raw_text=""):
    """
    Build the final import result dict from saved files and optional text.

    Args:
        save_dir: Directory containing saved files
        saved_files: List of saved file info dicts
        raw_text: Raw text response (fallback for summary)

    Returns:
        Dict with all import data ready for the Import page.
    """
    # Parse summary (prefer file, fall back to text)
    summary = parse_summary(save_dir)
    if summary is None and raw_text:
        summary = extract_summary_from_text(raw_text)

    # Build file inventory
    file_inventory = {}
    for f in saved_files:
        name = f["name"]
        if name == "summary.json":
            continue  # Already parsed
        elif name == "description.md":
            file_inventory["description"] = f
        elif name == "testdata.zip":
            file_inventory["testdata"] = f
        elif name == "checker.cpp":
            file_inventory["checker"] = f
        elif name == "generator.cpp":
            file_inventory["generator"] = f
        elif name == "generator_script.txt":
            file_inventory["generator_script"] = f
        elif name == "interactive.cpp":
            file_inventory["interactive"] = f
        elif name.startswith("sol_"):
            file_inventory.setdefault("solutions", []).append(f)
        elif any(
            name.lower().endswith(ext)
            for ext in (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp")
        ):
            file_inventory.setdefault("images", []).append(f)

    return {
        "summary": summary or {},
        "files": file_inventory,
        "save_dir": save_dir,
        "all_files": saved_files,
    }
