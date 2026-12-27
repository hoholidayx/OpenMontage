---
name: breeze-tts
description: Use the NAS Studio Breeze provider for LAN-only narration through tts_selector.
---

# Studio narration

Read the registry's breeze_tts info. Choose a registered voice alias from voices.
The NAS selector is pinned to breeze_tts. Use plain text and a project-local
assets/audio/*.wav output. Keep direction in instructions, separate from speech.
Preserve punctuation and paragraph breaks. The provider inserts a 350 ms paragraph pause.
Set seed for reproducible comparisons. Use speed 0.8–1.25 for local atempo.
Do not supply reference data, URLs, commands, credentials or arbitrary models.

Use sample_mode for approval samples. Review pronunciation and the last sentence
before batch work. Record the returned job_id, voice_revision, model, seed,
parameters, audio_duration_seconds and output path in the asset manifest.
Identical calls resume the same local job. An uncertain response needs manual
verification of the Studio log before a new request_id is authorized. Never
retry an uncertain request automatically or route to another provider.
