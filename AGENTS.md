# Falken and FV adapter parity

When a change affects a user-visible behavior shared by Claude Code and Codex, check both adapters, whichever one prompted the change. Add regression coverage to `npm test` that exercises the behavior through each adapter and asserts what the user sees.

If a provider cannot support the behavior, document the limitation in the user-facing documentation. Name the provider, explain why, and describe what users should expect. Test the supported behavior and any fallback the other adapter provides.

Keep each provider's native transport and existing safety checks. Include the behavior exercised and the result for each adapter, along with any documented limitation, in the independent release review. Keep personal approval policies and credentials outside this repository.
