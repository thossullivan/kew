# Choosing a Local Model

This page helps you pick a local model behind kew's Node-free `[agent.fx]` runner (recommended) or `[agent.custom]` adapter and an external OpenAI/Anthropic-compatible proxy (such as Switchyard, Ollama, vLLM, LiteLLM, or Lemonade Server). Local models change three things:

- **$0 per run** - no API bills
- **Nothing leaves the machine** - full data locality
- **Wall-clock and watts, not dollars** - the real cost axis

## Sizing to Your RAM

- ~7–9B models fit comfortably on 16GB RAM
- 30B **MoE** (e.g. Qwen3-Coder-30B-A3B, ~3B active) fits ~32GB and runs faster than a dense 30B
- Dense 30B+ models need more RAM

## Pick a Coding-Tuned Model

Tool-calling reliability matters most. Coder-tuned models (Qwen2.5-Coder, Qwen3-Coder) emit valid tool calls far more reliably than general-purpose chat models.

## Set an Adequate Context Window

The default 4,096-token context window is too small for kew's prompts and repo context. Raise your local server's context limit to at least 32k tokens; see [Runner Troubleshooting](runners/troubleshooting.md#context-window-too-small).

## Pricing Prefix

Route local models with a `local/` or `custom/` model prefix (for example `local/qwen3-coder:30b`) so kew meters them at `$0.00` without failing pricing completeness checks.