# LLM Configuration

Set one of these backends via environment variables:

- `LLM_BACKEND=mock` (default, no API calls)
- `LLM_BACKEND=vllm` with `AI_API_URL` (remote vLLM, OpenAI-compatible `/v1/chat/completions`; `AI_API_KEY` optional)
- `LLM_BACKEND=google` with `GOOGLE_API_KEY`

Any other value, or a blank required setting, is an error; it never falls back to mock.

Optional:
- `AI_MODEL` (default when unset: BIRC-LLM; blank is an error)
- `GOOGLE_MODEL` (default when unset: gemma-4-31b-it; blank is an error)

vLLM requests always send `reasoning_effort: "none"` (thinking disabled).
