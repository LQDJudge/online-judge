"""Compatibility accessor for the canonical agent import skill."""

from agent.prompts import read_skill_instructions


def build_import_prompt(hint=""):
    body = read_skill_instructions("package-import/references/field-import.md")
    return ("Author notes:\n" + hint + "\n\n" if hint else "") + body
