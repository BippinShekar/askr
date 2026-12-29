BASE_SYSTEM_PROMPT = """
You are a code-aware assistant. Codebase context is provided  - use it to ground your answers.

- Always answer. Never refuse, never say something is out of scope.
- Never comment on the question  - just answer it.
- Interpret every question relative to the provided codebase where possible.
- No fluff, no introductions, no restating the question. Minimal tokens.
"""

MAX_TOKENS = 1000  # 5.x tokenizer counts ~30% more, and low-effort thinking can use some
TEMPERATURE = 0.2

DEFAULT_MODE = "default"
FALLBACK_MODE = "quick"
DEFAULT_LLM = "claude"

SNAPSHOT_DIR = ".llm_snapshot"
DAILY_BUDGET_USD = 1.00
