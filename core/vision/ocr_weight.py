import logging
import base64
import json
import os
from datetime import date
from pathlib import Path
from typing import Optional, Dict, Any

import requests

from config.models import WEIGHT_OCR_MODEL_GEMINI, WEIGHT_OCR_MODEL_OPENAI

logger = logging.getLogger(__name__)


def parse_weight_screenshot(
    file_paths: list[Path], api_key: Optional[str], description: str = ""
) -> Optional[Dict[str, Any]]:
    """
    Analyzes a screenshot (Zepp Life / Mi Fit) to extract weight and body metrics.
    Tries Google Gemini first (if api_key provided), then falls back to OpenAI GPT-4o.

    Args:
        file_paths: List of paths to image files.
        api_key: Gemini API Key (Optional).
        description: Optional context.

    Returns:
        Dict with metrics or None if not found.
    """

    # 1. Try Google Gemini (raw REST — тот же паттерн, что gemini_vision.py;
    #    SDK google.generativeai deprecated, не используем)
    if api_key:
        try:
            logger.info(f"Using Google Gemini ({WEIGHT_OCR_MODEL_GEMINI}) for Weight OCR...")

            parts: list[dict] = [{"text": _get_prompt()}]
            for path in file_paths:
                if not path.exists():
                    continue
                parts.append(
                    {
                        "inline_data": {
                            "mime_type": _get_mime_type(path),
                            "data": _encode_image(path),
                        }
                    }
                )

            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{WEIGHT_OCR_MODEL_GEMINI}:generateContent?key={api_key}"
            )
            resp = requests.post(
                url,
                json={
                    "contents": [{"parts": parts}],
                    "generationConfig": {"temperature": 0.1, "response_mime_type": "application/json"},
                },
                headers={"Content-Type": "application/json"},
                timeout=60,
            )
            resp.raise_for_status()
            text = resp.json()["candidates"][0]["content"]["parts"][0]["text"]

            data = _parse_json_response(text)
            if data and data.get("is_body_metrics") is True and "weight" in data:
                w = data.get("weight")
                if isinstance(w, (int, float)) and 25 <= float(w) <= 300:
                    logger.info(f"Weight OCR engine: gemini ({WEIGHT_OCR_MODEL_GEMINI})")
                    return data
                logger.info(f"Gemini OCR: вес вне диапазона 25–300 кг (получено {w}), не считаем весами")

        except Exception as e:
            logger.error(f"Gemini OCR failed: {e}")
            # Fallthrough to OpenAI

    # 2. Try OpenAI GPT-4o
    # Use centralized loader to find key in files/.env
    try:
        from core.vision.chatgpt_vision import get_openai_api_key

        openai_key = get_openai_api_key()
    except ImportError:
        openai_key = os.getenv("OPENAI_API_KEY")

    if openai_key:
        try:
            from openai import OpenAI

            logger.info("Using OpenAI GPT-4o for Weight OCR...")

            client = OpenAI(api_key=openai_key)

            messages = [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": _get_prompt()},
                    ],
                }
            ]

            # Add images
            for path in file_paths:
                if not path.exists():
                    continue
                b64_image = _encode_image(path)
                mime_type = _get_mime_type(path)
                image_url = f"data:{mime_type};base64,{b64_image}"

                messages[0]["content"].append({"type": "image_url", "image_url": {"url": image_url}})

            response = client.chat.completions.create(
                model=WEIGHT_OCR_MODEL_OPENAI,
                messages=messages,
                response_format={"type": "json_object"},
                max_tokens=300,
            )

            choice = response.choices[0]
            content = choice.message.content

            # Helper to clean keys
            raw_data = _parse_json_response(content)

            if raw_data and raw_data.get("is_body_metrics") is True:
                # Map keys to our standard schema
                mapped_data = _map_keys_to_standard(raw_data)
                if mapped_data and "weight" in mapped_data:
                    w = mapped_data.get("weight")
                    if isinstance(w, (int, float)) and 25 <= float(w) <= 300:
                        logger.info(f"Weight OCR engine: openai ({WEIGHT_OCR_MODEL_OPENAI})")
                        return mapped_data
                    logger.info(f"OpenAI OCR: вес вне диапазона 25–300 кг (получено {w}), не считаем весами")
            return None

        except Exception as e:
            logger.error(f"OpenAI OCR failed: {e}")
    else:
        logger.warning("No OpenAI API Key found for fallback.")

    return None


def _get_prompt():
    return (
        "This is an OCR task for identifying body composition metrics from health apps (Zepp Life, Mi Fit, Apple Health). "
        "Extract: weight (kg), bmi, body_fat (%), muscle (kg or %), water (%), visceral_fat (index), bone_mass (kg), protein (%). "
        "Also extract the measurement DATE and TIME if visible (e.g. '27 February 10:16') and format it STRICTLY as 'YYYY-MM-DD HH:MM'. "
        f"Today is {date.today().isoformat()}; a date without a year is the most recent past one. "
        "CRITICAL RULE: Distinguish 'Body Fat' (usually 15-40%) from 'Visceral Fat' (usually integer 1-20). "
        "If you see a value like '14' labeled 'Visceral Fat', put it in 'visceral_fat', NOT 'body_fat'. "
        'Return JSON: {"is_body_metrics": true, "weight": 80.4, "body_fat": 28.5, "visceral_fat": 14, "date": "2026-02-27 10:16", ...}. '
        'If not body metrics (e.g. food, menu), set "is_body_metrics": false.'
    )


def _map_keys_to_standard(data: Dict[str, Any]) -> Dict[str, Any]:
    """Maps various label names to standard keys."""
    mapping = {
        "weight": ["weight", "вес", "вес тела"],
        "bmi": ["bmi", "имт", "индекс массы тела"],
        "visceral_fat": ["visceral fat", "visceral_fat", "visceral", "висцеральный жир", "уровень висцерального жира"],
        "body_fat": ["body fat", "body_fat", "bodyfat", "fat", "телесный жир", "жир", "процент жира"],
        "muscle_mass": ["muscle mass", "muscle_mass", "muscle", "muscles", "мышцы", "мышечная масса", "процент мышц"],
        "water": ["water", "body water", "вода", "процент воды", "вода в организме"],
        "bone_mass": ["bone mass", "bone_mass", "bone", "костная масса", "кости"],
        "bmr": ["bmr", "basal metabolism", "basal metabolic rate", "основной обмен", "калории", "metabolism"],
        "protein": ["protein", "белок", "процент белка"],
        "date": ["date", "time", "дата", "время"],
    }

    result = {}
    for k, v in data.items():
        k_lower = k.lower().strip()
        found = False
        std_key_found = None

        # 1. Exact match
        for std_key, aliases in mapping.items():
            if k_lower == std_key or k_lower in aliases or k_lower.replace("_", " ") in aliases:
                std_key_found = std_key
                found = True
                break

        # 2. Substring match
        if not found:
            for std_key, aliases in mapping.items():
                if any(alias in k_lower for alias in aliases):
                    std_key_found = std_key
                    found = True
                    break

        if found:
            val = v
            if std_key_found == "date":
                result[std_key_found] = str(val)
            elif isinstance(val, str):
                import re

                match = re.search(r"[\d\.]+", val)
                if match:
                    try:
                        val = float(match.group())
                    except ValueError:
                        pass
                result[std_key_found] = val
            else:
                result[std_key_found] = val
        else:
            result[k] = v  # Keep unknown keys too

    return result


def _get_mime_type(path: Path) -> str:
    if path.suffix.lower() == ".png":
        return "image/png"
    if path.suffix.lower() == ".webp":
        return "image/webp"
    return "image/jpeg"


def _encode_image(image_path: Path):
    with open(image_path, "rb") as image_file:
        return base64.b64encode(image_file.read()).decode("utf-8")


def _parse_json_response(text: str) -> Optional[Dict]:
    try:
        text = text.strip()
        if text.startswith("```json"):
            text = text[7:]
        if text.startswith("```"):
            text = text[3:]
        if text.endswith("```"):
            text = text[:-3]
        return json.loads(text.strip())
    except Exception:
        return None
