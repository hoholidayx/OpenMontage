---
name: comfybridge-image
description: Use OpenMontage image_selector with the private LAN ComfyBridge image provider.
---

# ComfyBridge images

Check the registry and deployment status first. A degraded deployment allows discovery only.
Respect the pipeline stage and sample approval. Never enable generation from a tool call.
Use image_selector with preferred_tool=comfybridge_image. Do not substitute cloud or stock
providers, direct ComfyUI workflows, or remote image URLs.

- Write one explicit PNG under the current project's assets/images per call.
- Use chatr-omni with preset fast for drafts, quality for approved detail passes.
  Select qwen-image-2.1 explicitly only when requested. Set aspect_ratio or both width
  and height (64–2048, multiples of 32). Omission selects auto.
- Describe subject, action, environment, light and framing in prompt. For generation
  omit references. For edit use generation_mode=edit and image_path or ordered
  image_paths (1–10 project-local still PNG, JPEG or WebP files). State what to
  preserve and what to change using <image1>, <image2> in input order.
- Only request pose_control=true for ChatR Omni with exactly two references.
  Identify the character and known pose depth map by their actual numbers in prompt.
  Check pose_control_supported and pose_control_applied before accepting.
  Never infer depth from image count. For arm extensions, specify a wide view
  with headroom and inspect fingertips and feet, even when pose control ran.
- Use a stable external_task_id per project asset attempt. Repeat the identical
  call to resume. Inputs are frozen at first submission. Use a fresh output path
  and ID for intentional variants after approval. Never auto-retry an inspect_job.
- Record task_id, model, preset, actual seed_used, dimensions, sha256, ordered
  references, pose evidence and artifact path. Edits can select a fresh seed.
  Only checkpoint a completed, verified file. Review continuity and framing.
