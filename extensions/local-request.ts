// The requests this package makes to its own endpoint on this computer. They use node:http instead of fetch: on macOS,
// the fetch of several Node versions (24.15 to 24.22.2, 25.8 to 25.9 and 26.0 to 26.4) throws where nothing can catch it
// when a connection is reset as it opens, which an endpoint that is exiting does to setup. This file is part of the
// shared core.
import http from "node:http";

type Options = { method?: string; headers?: Record<string, string>; body?: string; signal?: AbortSignal };

/** Ask `url` and answer as fetch does: a Response once the headers arrive, and a rejection whose `cause` is the
 * connection's error. When `signal` ends the request, the rejection is the signal's reason. Unlike fetch, it follows no
 * redirect and keeps no connection open for a later request. */
function request(url: string, options: Options = {}): Promise<Response> {
  const { method = "GET", body, signal } = options;
  // Node's shared agent, because an agent of its own would skip the proxy a sandbox may require (NODE_USE_ENV_PROXY).
  const headers = { ...options.headers, connection: "close" };
  return new Promise((resolve, reject) => {
    const failure = (error: Error) =>
      signal?.aborted ? signal.reason : new TypeError("request failed", { cause: error });
    const sent = http.request(url, { method, headers, signal }, (answer) => {
      const content = new ReadableStream<Uint8Array>({
        start(controller) {
          answer.on("data", (chunk: Uint8Array) => controller.enqueue(chunk));
          answer.on("end", () => controller.close());
          answer.on("error", (error) => controller.error(failure(error)));
        },
        cancel() {
          sent.destroy();
        },
      });
      const status = answer.statusCode ?? 0;
      try {
        // A Response with one of these statuses may have no body.
        resolve(new Response([204, 205, 304].includes(status) ? null : content, { status }));
      } catch (error) {
        sent.destroy();
        reject(error);
      }
    });
    sent.on("error", (error) => reject(failure(error)));
    sent.end(body);
  });
}

/** Every request to the endpoint goes through `local.fetch`, which tests replace. */
export const local = { fetch: request };
