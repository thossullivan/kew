# Local Runner Troubleshooting

This page covers the common failures when kew runs against a local
OpenAI-compatible endpoint. Each section gives the symptom and the fix.

## Context window too small

**Symptom:** The run fails with an HTTP 400 `context_length_exceeded` / "exceeds the available context size".

**Fix:** The model was loaded with too small a context (e.g. the default 4096 tokens); reload it with a larger context (16k+), since kew's prompt plus the files the agent reads can exceed 4k quickly.

## No model loaded

**Symptom:** Requests return an empty models list or a model-not-found error.

**Fix:** Load/pull a model into your local server first, and confirm the served model id matches the `local/<model-id>` or `custom/<model-id>` entry in `kew.toml`.

## Wrong port / base_url

**Symptom:** Connection refused.

**Fix:** Confirm the server's port and set `[agent.custom] base_url` / `[agent.fx] base_url` (for example `http://127.0.0.1:11434/v1`) or `[inference_transport.switchyard] endpoint` (origin only, no path, for example `http://127.0.0.1:4000`) to match your local proxy.

## Slow first token

**Symptom:** Long pause before output.

**Note:** Local inference is wall-clock-bound, not a hang; larger models are slower on CPU/GPU without an NPU.