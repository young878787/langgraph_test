# LLM Configuration

Set one of these backends via environment variables:

- `LLM_BACKEND=mock` (default, no API calls)
- `LLM_BACKEND=vllm` with `AI_API_URL` (remote vLLM, OpenAI-compatible `/v1/chat/completions`; `AI_API_KEY` optional)
- `LLM_BACKEND=google` with `GOOGLE_API_KEY`

Optional:
- `AI_MODEL` (default: BIRC-LLM)
- `GOOGLE_MODEL` (default: gemini-1.5-flash)

vLLM requests always send `reasoning_effort: "none"` (thinking disabled).
