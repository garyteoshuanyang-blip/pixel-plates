"""AI Vision service for food photo analysis.

Model configuration — env-overridable so a model retirement is a config change,
not a code edit + redeploy:
    VISION_MODEL       primary   (default: deepseek/deepseek-v4.1-flash-1017)
    VISION_FALLBACK    secondary (default: z-ai/glm-5.3-flash)
    VISION_MAX_TOKENS  default 3000

WHY THE FALLBACK AND THE HIGH TOKEN BUDGET:
  * google/gemini-2.5-flash was retired by OpenRouter (HTTP 404) and every call
    silently became 0 calories. Never depend on a single vendor again.
  * Current-generation models REASON before answering. DeepSeek emits ~1,200-1,400
    completion tokens for one food photo, so the old 800-token budget truncated
    the JSON mid-object; json.loads then rejected it -> 0 calories. A generous
    budget is REQUIRED, not optional.

Failure contract: every public function returns a dict carrying an "error" key
when the analysis did not happen, so callers can surface it (see create_meal in
main.py). A failed analysis is never presented as a bare, unexplained zero.
"""
import httpx
import json
import os
import base64

OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
VISION_MODEL = os.getenv("VISION_MODEL", "deepseek/deepseek-v4.1-flash-1017")
VISION_FALLBACK = os.getenv("VISION_FALLBACK", "z-ai/glm-5.3-flash")
VISION_MAX_TOKENS = int(os.getenv("VISION_MAX_TOKENS", "3000"))

API_URL = "https://openrouter.ai/api/v1/chat/completions"


class VisionError(RuntimeError):
    """A model call failed in a way the caller must be told about."""


def _get_key(r, *keys, default: float = 0):
    """Try multiple key names (Gemini vs GPT-4o style JSON)."""
    for k in keys:
        val = r.get(k)
        if val is not None:
            return val
    return default


def _extract_json(content: str) -> dict:
    """Pull a JSON object out of a model reply, tolerating prose and fences."""
    if not content or not content.strip():
        raise VisionError("model returned empty content")
    raw = content.strip()
    if "```json" in raw:
        raw = raw.split("```json")[1].split("```")[0].strip()
    elif "```" in raw:
        raw = raw.split("```")[1].split("```")[0].strip()
    if not raw.startswith("{"):
        i = raw.find("{")
        if i == -1:
            raise VisionError(f"no JSON object found in reply: {raw[:120]!r}")
        raw = raw[i:]
    return json.loads(raw)


async def _chat(client: httpx.AsyncClient, model: str, content, max_tokens: int) -> dict:
    """One model call. Raises VisionError on ANY failure — never returns junk."""
    resp = await client.post(
        API_URL,
        headers={"Authorization": f"Bearer {OPENROUTER_API_KEY}",
                 "Content-Type": "application/json"},
        json={"model": model, "messages": [{"role": "user", "content": content}],
              "max_tokens": max_tokens},
    )
    # httpx does NOT raise on 4xx by default. Without this check a 404 becomes a
    # KeyError on data["choices"] — which the old code read as "0 calories".
    if resp.status_code != 200:
        raise VisionError(f"{model} HTTP {resp.status_code}: {resp.text[:200]}")

    data = resp.json()
    choices = data.get("choices") or []
    if not choices:
        raise VisionError(f"{model} returned no choices: {str(data)[:200]}")

    ch = choices[0]
    out = (ch.get("message") or {}).get("content")
    if not out:
        raise VisionError(
            f"{model} returned empty content (finish_reason={ch.get('finish_reason')}); "
            f"raise VISION_MAX_TOKENS above {max_tokens}"
        )
    return _extract_json(out)


async def _call_with_fallback(client: httpx.AsyncClient, content, max_tokens: int):
    """Try the primary model, then the fallback vendor. Returns (parsed, error)."""
    errors = []
    for model in (VISION_MODEL, VISION_FALLBACK):
        if not model:
            continue
        try:
            return await _chat(client, model, content, max_tokens), None
        except Exception as e:                                    # noqa: BLE001
            errors.append(f"{model}: {e}")
    return None, " | ".join(errors)


def _zeros(error: str) -> dict:
    return {"total_calories": 0, "protein_g": 0, "carbs_g": 0, "fat_g": 0, "fiber_g": 0,
            "foods": [], "scan_type": "error", "serving_size": "", "comment": "",
            "error": error}


async def analyze_food_photo(image_path: str) -> dict:
    """Analyze any food-related image using OpenRouter vision API.
    Auto-detects the type of image:
    - Food photo: estimate nutritional content
    - Nutrition label: extract exact per-serving values
    - Receipt / order list: list food items + estimate macros
    """
    if not OPENROUTER_API_KEY:
        return _zeros("OPENROUTER_API_KEY is not configured")

    with open(image_path, "rb") as f:
        image_data = base64.b64encode(f.read()).decode("utf-8")

    prompt = (
        "Examine this image and determine what it shows. It could be:\n"
        "1. A FOOD PHOTO — estimate the nutritional content\n"
        "2. A NUTRITION LABEL — extract the exact per-serving values\n"
        "3. A RECEIPT or FOOD ORDER LIST — list every food item with estimated macros\n\n"
        "Respond ONLY with valid JSON (no markdown, no code blocks):\n"
        '{"scan_type": "food|label|receipt", '
        '"foods": [{"name": "...", "calories": N, "protein_g": N, "carbs_g": N, "fat_g": N, "fiber_g": N}], '
        '"total_calories": N, "total_protein_g": N, "total_carbs_g": N, "total_fat_g": N, "total_fiber_g": N, '
        '"comment": "Short 1-line nutrition insight (e.g. High protein, moderate fat — good post-workout meal, or Heavy on carbs watch portion size, or Balanced meal with good macros)"'
        '}\n\n'
        "Rules:\n"
        "- If nutrition label: read the printed serving size and per-serving numbers exactly. "
        "Set scan_type='label'. Use serving_size field if possible.\n"
        "- If receipt/order: list each food item as a separate entry in foods[]. "
        "Total should be sum of all items. Set scan_type='receipt'.\n"
        "- If food photo: estimate portions visually. Set scan_type='food'.\n"
        "- Keep realistic values. If unsure, make a reasonable estimate."
    )

    content = [
        {"type": "text", "text": prompt},
        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_data}"}},
    ]

    async with httpx.AsyncClient(timeout=60) as client:
        result, error = await _call_with_fallback(client, content, VISION_MAX_TOKENS)

    if result is None:
        return _zeros(error or "all vision models failed")

    return {
        "total_calories": _get_key(result, "total_calories", "calories", default=0),
        "protein_g": _get_key(result, "total_protein_g", "protein_g", "protein"),
        "carbs_g": _get_key(result, "total_carbs_g", "carbs_g", "carbs"),
        "fat_g": _get_key(result, "total_fat_g", "fat_g", "fat"),
        "fiber_g": _get_key(result, "total_fiber_g", "fiber_g", "fiber", default=0),
        "foods": result.get("foods", []),
        "scan_type": result.get("scan_type", "food"),
        "serving_size": result.get("serving_size", ""),
        "comment": result.get("comment", ""),
    }


async def adjust_meal_nutrition(meal_name: str, current_calories: float, current_protein: float, current_carbs: float, current_fat: float, current_fiber: float, adjustment_text: str) -> dict:
    """Use AI to adjust meal nutrition based on user's natural language edit.
    e.g. 'I didn't eat the rice', 'the portion was smaller', 'I added extra egg'.
    Returns adjusted values that the user can review before saving.
    On failure the meal's existing values are returned unchanged — never zeros.
    """
    keep = {"calories": current_calories, "protein_g": current_protein,
            "carbs_g": current_carbs, "fat_g": current_fat, "fiber_g": current_fiber}
    if not OPENROUTER_API_KEY:
        return {**keep, "error": "OPENROUTER_API_KEY is not configured"}

    prompt = (
        f"A meal was logged as '{meal_name}' with these estimated values:\n"
        f"- Calories: {current_calories}\n"
        f"- Protein: {current_protein}g\n"
        f"- Carbs: {current_carbs}g\n"
        f"- Fat: {current_fat}g\n"
        f"- Fiber: {current_fiber}g\n\n"
        f"The user says: \"{adjustment_text}\"\n\n"
        "Adjust the nutrition based on what the user described. "
        "Respond ONLY with valid JSON (no markdown, no code blocks):\n"
        '{"calories": N, "protein_g": N, "carbs_g": N, "fat_g": N, "fiber_g": N}\n'
        "Keep values realistic for a single meal. If unsure, make a reasonable estimate."
    )

    async with httpx.AsyncClient(timeout=45) as client:
        result, error = await _call_with_fallback(client, prompt, 1500)

    if result is None:
        return {**keep, "error": error or "all vision models failed"}

    return {
        "calories": _get_key(result, "calories", default=current_calories),
        "protein_g": _get_key(result, "protein_g", "protein", default=current_protein),
        "carbs_g": _get_key(result, "carbs_g", "carbs", default=current_carbs),
        "fat_g": _get_key(result, "fat_g", "fat", default=current_fat),
        "fiber_g": _get_key(result, "fiber_g", "fiber", default=current_fiber),
    }


async def analyze_food_text(food_description: str) -> dict:
    """Estimate nutrition for a free-text dish description.
    On failure returns zeros WITH an error key so the caller can surface it.
    """
    if not OPENROUTER_API_KEY:
        return _zeros("OPENROUTER_API_KEY is not configured")

    prompt = (
        f"Estimate the nutrition for: '{food_description}'. "
        "Use realistic values for standard servings.\n"
        "Rules:\n"
        "- If you know the food, give a realistic estimate. E.g. 'chicken rice, 1 plate' ≈ 600 cal, 25g protein, 70g carbs, 15g fat.\n"
        "- If the description includes a quantity like '1 bowl', '2 slices', 'half plate', factor that in.\n"
        "- If unsure of the exact value, make a reasonable estimate anyway — never return 0 for a real food.\n"
        "- Keep values realistic for a single meal portion.\n"
        "Respond ONLY with valid JSON:\n"
        '{"foods": [{"name": "...", "calories": N, "protein_g": N, "carbs_g": N, "fat_g": N, "fiber_g": N}], '
        '"total_calories": N, "total_protein_g": N, "total_carbs_g": N, "total_fat_g": N, "total_fiber_g": N, '
        '"comment": "Short 1-line nutrition insight (e.g. High protein, moderate fat or Heavy on carbs or Balanced meal with good macros)"}'
    )

    retry_prompt = (
        f"I asked you to estimate the nutrition for: '{food_description}'. "
        "You returned 0 for all values, which means you didn't produce a real estimate. "
        "This is a real food - give me your best estimate using standard portion sizes. "
        "Even an approximation is better than 0.\n"
        "Respond ONLY with valid JSON:\n"
        '{"foods": [{"name": "...", "calories": N, "protein_g": N, "carbs_g": N, "fat_g": N, "fiber_g": N}], '
        '"total_calories": N, "total_protein_g": N, "total_carbs_g": N, "total_fat_g": N, "total_fiber_g": N, '
        '"comment": "Short 1-line nutrition insight"}'
    )

    last_error = "no attempt made"
    async with httpx.AsyncClient(timeout=45) as client:
        for attempt, current_prompt in enumerate([prompt, retry_prompt]):
            result, error = await _call_with_fallback(client, current_prompt, VISION_MAX_TOKENS)
            if result is None:
                last_error = error or "all vision models failed"
                continue
            cals = _get_key(result, "total_calories", "calories", default=0)
            pro = _get_key(result, "total_protein_g", "protein_g", "protein")
            # First attempt returned all zeros — retry with the firmer prompt
            if attempt == 0 and cals == 0 and pro == 0:
                last_error = "model returned all zeros"
                continue
            return {
                "total_calories": cals,
                "protein_g": pro,
                "carbs_g": _get_key(result, "total_carbs_g", "carbs_g", "carbs"),
                "fat_g": _get_key(result, "total_fat_g", "fat_g", "fat"),
                "fiber_g": _get_key(result, "total_fiber_g", "fiber_g", "fiber", default=0),
                "foods": result.get("foods", []),
                "comment": result.get("comment", ""),
            }

    return _zeros(last_error)
