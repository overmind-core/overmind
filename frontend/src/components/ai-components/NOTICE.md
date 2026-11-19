# AI SDK Agents components

Adapted from the authenticated AI SDK Agents registry on 2026-11-16:

- https://www.aisdkagents.com/ai-components/prompt-input (frame; existing runtime owns drafts and uploads)
- https://www.aisdkagents.com/ai-components/chat-thread
- https://www.aisdkagents.com/ai-components/tool-call-card
- https://www.aisdkagents.com/ai-components/workflow-step
- https://www.aisdkagents.com/ai-components/step-picker (search and keyboard selection)
- https://www.aisdkagents.com/ai-components/workflow-canvas

These are purchased source components, not an assertion of an open-source licence.
Local adaptations use Overmind tokens, glyphs, measured telemetry and execution records.
The registry credential is not part of the application. The project owner confirmed
separate permission to publish these adaptations on 2026-11-18. These components
remain third-party source; that permission does not assign them an open-source licence.

Additional chat adaptations:

- https://www.aisdkagents.com/ai-components/selection-actions — selection, quote and contextual question toolbar.
- https://www.aisdkagents.com/ai-components/message-actions — clipboard feedback and compact action row; uses the existing Overmind buttons.
- https://www.aisdkagents.com/ai-components/thinking-state — live activity labels; no demo steps or inferred elapsed times.
- https://www.aisdkagents.com/ai-components/interrupted-reply — retained interruption notice with explicit follow-up draft. Automatic continuation disabled.

Ratings, message branches and model switching are omitted because this conversation does not persist those operations. Selection actions and follow-ups edit the existing composer draft; they never dispatch work themselves.

- https://www.aisdkagents.com/ai-components/cursor-questions-panel — sequential choices and free-text answers, persisted by native research questions.
- https://www.aisdkagents.com/ai-components/ghost-completion — inline suffix, Tab/word acceptance and dismissal, using local prompt candidates without model requests.
