#!/usr/bin/env python3
"""
refresh_copy.py
===============
Rewrites the YouTube title, hook and challenge of a prompt for a repeat cycle, so a lesson
published again does not reuse the exact wording of the earlier versions.

    python refresh_copy.py request.json response.json

request.json  : {"prompt", "title", "hook", "challenge", "previous": [{"title","hook","challenge"}],
                 "keep_title": bool, "series": {"name","part","total"} | null}
response.json : {"ok": true, "title": ..., "hook": ..., "challenge": ...}   or {"ok": false, "reason": ...}

Always exits 0: daily_workflow.py falls back to the original wording when ok is false.
Uses the resilient Gemini helper inside lastly_tutor_advanced.py (same model fallback chain).
"""
import json
import re
import sys


def _write(path, payload):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)


def _key_terms(title: str):
    return re.findall(r"[A-Za-z_][A-Za-z_0-9]*\(\)|\*{1,2}[A-Za-z_]+", title or "")


def _one_line(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().strip('"')


def main() -> int:
    req_path, out_path = sys.argv[1], sys.argv[2]
    req = json.load(open(req_path, encoding="utf-8"))

    try:
        import lastly_tutor_advanced as tutor            # reuses the model fallback helper
    except BaseException as exc:                          # includes SystemExit from missing keys
        _write(out_path, {"ok": False, "reason": f"could not load the tutor module: {exc!r}"})
        return 0

    previous = req.get("previous") or []
    used = "\n".join(f'- title: {p.get("title")} | hook: {p.get("hook")} | challenge: {p.get("challenge")}'
                     for p in previous[-5:]) or "- (none)"
    series = req.get("series")
    keep_title = bool(req.get("keep_title"))
    terms = _key_terms(req.get("title", ""))

    rules = [
        "hook: ONE sentence that opens on a surprising result or a bug a beginner would hit, at most 140 "
        "characters, no greeting, no emoji, and nothing that is not true of Python.",
        "challenge: " + {
            "guess": "ONE question asking viewers to guess the output of a tiny piece of code written inline, "
                     "with exactly one correct answer",
            "bug": "show one short line of code containing exactly one real mistake and ask viewers to spot it",
            "project": "ONE question asking how viewers would use this lesson in a project of their own",
        }.get(req.get("ending_style"), "ONE sentence, a small task viewers answer in the comments")
        + ", at most 140 characters, never using the characters < or >.",
    ]
    if not keep_title:
        rules.insert(0, "title: at most 70 characters, search-style (what a beginner would type into YouTube), "
                        "no clickbait, no emoji, no hashtags"
                        + (f", and it MUST still contain these exact terms: {', '.join(terms)}" if terms else "") + ".")
    if series:
        last = series["part"] >= series["total"]
        rules.append(
            f"This is part {series['part']} of {series['total']} of the project '{series['name']}'. "
            + ("Say in the challenge that the project is complete." if last
               else f"Say in the challenge that part {series['part'] + 1} comes tomorrow.")
        )

    prompt = (
        "You write YouTube copy for CODINGFORFREEDOM, a beginner Python tutorial channel.\n"
        f"Lesson topic: {req.get('prompt')}\n"
        f"Current title: {req.get('title')}\nCurrent hook: {req.get('hook')}\nCurrent challenge: {req.get('challenge')}\n"
        f"Versions already published (do NOT reuse their wording):\n{used}\n\n"
        "Write a fresh version with different wording and a different angle on the same lesson.\n"
        "Rules:\n- " + "\n- ".join(rules) + "\n"
        'Return ONLY JSON like {"title": "...", "hook": "...", "challenge": "..."} with no markdown.'
    )

    try:
        text, _model = tutor._gemini_generate_text(prompt, label="COPY", max_rounds=2)
        text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
        data = json.loads(text[text.index("{"): text.rindex("}") + 1])
    except Exception as exc:
        _write(out_path, {"ok": False, "reason": f"Gemini copy refresh failed: {exc!r}"})
        return 0

    seen = {_one_line(v).lower() for p in previous for v in p.values() if isinstance(v, str)}
    seen |= {_one_line(req.get(k)).lower() for k in ("title", "hook", "challenge")}

    result = {"ok": True}
    hook = _one_line(data.get("hook"))
    challenge = _one_line(data.get("challenge"))
    if 15 <= len(hook) <= 200 and hook.lower() not in seen:
        result["hook"] = hook
    if 15 <= len(challenge) <= 200 and challenge.lower() not in seen and not re.search(r"[<>]", challenge):
        result["challenge"] = challenge
    if not keep_title:
        title = _one_line(data.get("title"))
        low = title.lower()
        if (10 <= len(title) <= 100 and low not in seen and not re.search(r"[<>#]", title)
                and all(t.lower() in low for t in terms)):
            result["title"] = title
    _write(out_path, result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
