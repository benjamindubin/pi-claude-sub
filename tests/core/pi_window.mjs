// One Pi window's endpoint start, as the extension makes it when a session starts: ensureEndpoint, with this process's
// environment. Prints one JSON line: whether it got the background service or an endpoint started on demand, or the
// error, and when it began, in milliseconds since 1970. The service table runs it.
import { writeFileSync } from "node:fs";
import { ensureEndpoint } from "../../extensions/endpoint.ts";

const started = Date.now();
if (process.env.PI_WINDOW_READY_FILE) writeFileSync(process.env.PI_WINDOW_READY_FILE, `${started}\n`);
try {
  const status = await ensureEndpoint();
  process.stdout.write(`${JSON.stringify({ service: status.service === true, started })}\n`);
} catch (error) {
  const message = error instanceof Error ? error.message : String(error);
  process.stdout.write(`${JSON.stringify({ error: message, started })}\n`);
}
process.exit(0);
