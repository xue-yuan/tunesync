import { enqueue } from "./api.js";
import { toast } from "./dom.js";

/** Queue links and report the outcome; resolves true when any were accepted. */
export async function queueLinks(inputs, hints) {
  try {
    const result = await enqueue(inputs, hints);
    if (result.jobs.length) {
      const onQueue = location.hash.startsWith("#queue");
      toast(`已排入 ${result.jobs.length} 項下載`, {
        action: onQueue ? null : { label: "查看", run: () => (location.hash = "queue") },
      });
    }
    for (const bad of result.rejected) {
      toast(`無法加入：${bad.input.slice(0, 60)}（${bad.reason}）`, { kind: "error" });
    }
    return result.jobs.length > 0;
  } catch (error) {
    toast(error.message, { kind: "error" });
    return false;
  }
}
