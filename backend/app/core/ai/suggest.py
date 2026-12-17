"""Failure → proposed fix. Caller applies the patch; this never writes."""
from __future__ import annotations

import asyncio
import json

import yaml

from .openai_compat import ProviderError


SUGGEST_SYSTEM = """You are an Ansible expert fixing a failed task. Given the failure
record and the playbook that produced it, propose ONE concrete fix.
Reply with ONLY a JSON object:
{
  "root_cause": "<one sentence>",
  "fix_summary": "<what to change and why, 1-3 sentences>",
  "target_path": "<relative path of the file to edit, usually the playbook>",
  "new_content": "<COMPLETE new content of target_path with the fix applied, or null>",
  "manual_steps": ["<step>"]
}
Rules:
- If a file edit fixes it, return the WHOLE corrected file in new_content (not a diff).
- Only propose editing the playbook you were given (or a vars file it references).
- Use real modules/parameters only; keep the change minimal.
- If the failure is environmental (auth, DNS, unreachable host, missing key), set
  new_content to null and put the human actions in manual_steps."""


def _suggest_user_prompt(failure: dict, playbook_path: str, playbook_content: str) -> str:
    return (
        "FAILURE RECORD:\n"
        + json.dumps(failure, indent=2, default=str)[:3000]
        + f"\n\nPLAYBOOK ({playbook_path or 'unknown'}):\n"
        + (playbook_content or "(not available)")[:6000]
    )


def _is_playbook(text: str) -> bool:
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError:
        # Vault and other custom tags don't load safely; judge by the shape.
        return any(line.startswith(("- hosts:", "  hosts:", "- import_playbook:"))
                   for line in text.splitlines())
    return (isinstance(doc, list) and bool(doc)
            and all(isinstance(p, dict) and any(k.split(".")[-1] in ("hosts", "import_playbook") for k in p)
                    for p in doc))


async def suggest_fix(failure: dict, *, playbook_path: str = "", playbook_content: str = "") -> dict:
    from app.core import ai

    provider, cfg = await ai.resolve_provider()
    if provider is None:
        raise RuntimeError("no AI provider configured")
    user = _suggest_user_prompt(failure, playbook_path, playbook_content)
    try:
        parsed = await asyncio.to_thread(ai._provider_json, provider, SUGGEST_SYSTEM, user, cfg)
    except ProviderError:
        # A whole file escaped into one JSON string goes wrong now and then; sampling again usually works.
        parsed = await asyncio.to_thread(ai._provider_json, provider, SUGGEST_SYSTEM, user, cfg)

    new_content = parsed.get("new_content")
    if not isinstance(new_content, str) or not new_content.strip():
        new_content = None
    manual_steps = [str(s) for s in (parsed.get("manual_steps") or []) if s]
    target = str(parsed.get("target_path") or playbook_path or "")
    # "Apply" overwrites the file, and smaller models like to answer with just the
    # corrected task. Never offer that as a replacement for a whole playbook.
    if (new_content and target.removeprefix("./") == playbook_path and _is_playbook(playbook_content)
            and not _is_playbook(new_content)):
        new_content = None
        manual_steps.append("The model returned only part of the playbook, so it cannot be applied "
                            "automatically. Make the change described above in the editor.")
    return {
        "provider": provider, "model": cfg.get("model", ""),
        "root_cause": str(parsed.get("root_cause") or ""),
        "fix_summary": str(parsed.get("fix_summary") or ""),
        "target_path": target,
        "new_content": new_content,
        "manual_steps": manual_steps,
        "validation": ai.validate_text(new_content or ""),
    }
