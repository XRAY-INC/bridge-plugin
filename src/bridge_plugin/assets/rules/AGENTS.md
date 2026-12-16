# Bridge Turn Status Bar

When a `[BRIDGE │ ...]` status line is present in your turn context (injected by a `PreInvocation` hook), echo the latest `[BRIDGE │ ...]` line verbatim on its own final line at the end of every reply.

- Only echo a `[BRIDGE │ ...]` line that was actually injected into this turn's context; if none is present (for example, the user disabled the status bar with `brg status-bar --disable` or `brg disable`), do not invent or print one.
