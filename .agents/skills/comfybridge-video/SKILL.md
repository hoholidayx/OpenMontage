---
name: comfybridge-video
description: Plan and verify image-guided H3 clips using the NAS video_selector.
---

# ComfyBridge video

Check registry status, the pipeline and sample approval. A degraded NAS deployment
allows discovery only. Do not enable generation, substitute stock/still/cloud tools,
upload references externally or use a raw workflow.

Use video_selector with preferred_tool=comfybridge_video and one new explicit
project assets/video/*.mp4 path per attempt. Set a stable external_task_id.
Use the original local still images in the same project.

- For image_to_video, reference_image_path guides the first frame and last_image_path
  guides the final frame. Either is valid alone. Describe action over time, motion
  of the camera, what to preserve and the desired sound.
- For reference_to_video use minimax-h3-omni and reference_image_paths in order,
  even for a single independent reference. Use <Picture 1>, <Picture 2> etc. in
  prompt. Optional first and last guides never consume independent numbers.
- Omni uses 8 steps and generates audio. Explicit minimax-h3-dwd uses 2 steps,
  accepts frame guides only and allows generate_audio=false for silent clips.
  Never switch models to work around an audio or input mismatch.
- Use duration (up to 10 seconds) or frames (1–240). At 24 fps the service rounds
  up to 5 + 17k frames. A five-second request delivers 124 frames. For framing,
  use aspect_ratio or explicit resolution within 921600 pixels per output frame.
- On timeout resume by repeating identical inputs. Keep request_id and task_id
  separate. Stop on inspect_job, multiple matches, or a workflow conflict.
  Never invent a new key for an uncertain submission.
- Check frame zero and the final decoded frame against the guides. A guide can
  influence the shot without reproducing its endpoint. For a precise opening,
  describe the initial layout and a short hold before any motion. Check for
  subject clipping and review the native audio level before mixing.
- Review continuity, timing, the last frame and audio content. Record both IDs,
  model, workflow and version, reference roles, actual duration, resolution, frames,
  sound, warnings, digest and verified artifact path. Only completed clips count
  toward the asset manifest. Trim in the editing stage when required.
