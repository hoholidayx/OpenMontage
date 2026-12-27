// Use the pinned Pi client's SQLite leases, segment cache and Speech protocol.
// No Pi agent, delivery hooks, API server or background worker are involved.
import {createHash} from "node:crypto";
import {readFileSync} from "node:fs";
import {join} from "node:path";
import {setTimeout as delay} from "node:timers/promises";
import {pathToFileURL} from "node:url";

const runtime = process.env.BREEZE_RUNTIME;
const dir = process.env.BREEZE_STATE_DIR;
const load = name => import(pathToFileURL(join(runtime, "src", name + ".ts")));
const {Store} = await load("store");
const {advance} = await load("speech");
const {resolveRequest} = await load("request");
const {decode, publish} = await load("audio");
const {args, output, requestId} = JSON.parse(readFileSync(0, "utf8"));
const config = {
  ...JSON.parse(readFileSync(join(runtime, "config.json"), "utf8")),
  bot: "openmontage", dir, outputDir: join(dir, "originals"),
};
const backend = config.backends.studio;
const store = new Store(dir, config.bot);

let activeId;
async function run() {
  const key = createHash("sha256").update(JSON.stringify([
    args, backend.baseURL, backend.model, backend.voices[args.voice],
    backend.cfg4, backend.cfg4Verified, requestId,
  ])).digest("hex");
  const origin = {sessionId: config.bot, sessionFile: output, originEntryId: "tts", toolCallId: key};
  const initial = store.enqueue(origin, config, {...args, async: false});
  activeId = initial.id;
  const signal = AbortSignal.timeout(870_000);
  const heartbeat = setInterval(() => store.renew(), 2000);
  try {
    while (true) {
      const current = store.get(initial.id);
      if (current.finished !== undefined) break;
      if (signal.aborted) return {job_id: current.id, state: "pending", error: "Resume with identical inputs"};
      const task = store.claim(current.id, current.stage);
      if (!task) {
        await delay(200);
        continue;
      }
      if (task.state === "blocked") task.stage = "assemble";
      await advance(task, store, signal);
      store.save(task);
      if (task.state === "blocked") break;
    }
  } finally {
    clearInterval(heartbeat);
  }
  const task = store.get(initial.id);
  const result = {
    job_id: task.id, state: task.state, voice: task.voice, voice_revision: task.revision,
    model: backend.model, seed: task.seed, speed: task.speed, speed_mode: task.speedMode,
    segments: task.count, completed_segments: task.index, cache_hits: task.hits,
  };
  if (task.state !== "completed") return {...result, error: task.error};
  // Reconstruct only public parameters. Never expose references, transcript or plan.
  const {plan} = resolveRequest(config, {...args, seed: task.seed});
  const {temperature, top_p, top_k, stream, cfg_scale, instruct} = plan.body;
  const audio = decode(readFileSync(task.file));
  if (audio.rate !== task.metadata.sample_rate || audio.channels !== task.metadata.channels ||
      audio.pcm.length !== Math.round(task.metadata.duration_seconds * audio.rate) * audio.channels * 2 ||
      !audio.pcm.some(byte => byte !== 0)) throw Error("Invalid original");
  const meta = await publish([audio], output, 1, signal);
  return {
    ...result, cached: initial.state === "completed" || task.hits === task.count,
    sample_rate: meta.sample_rate, channels: meta.channels, audio_duration_seconds: meta.duration_seconds,
    parameters: {temperature, top_p, top_k, stream, cfg_scale, instruct,
                 segments: plan.segments.map(s => s.params)},
  };
}

try {
  process.stdout.write(JSON.stringify(await run()));
} catch {
  // Do not return raw exception text: the request contains a private voice mapping.
  process.stdout.write(JSON.stringify({
    job_id: activeId, state: activeId ? "interrupted" : "failed",
    error: activeId ? "Check the saved Pi task and WAV. Resume with identical inputs."
                    : "Check Pi speech configuration and task storage.",
  }));
} finally {
  store.close();
}
