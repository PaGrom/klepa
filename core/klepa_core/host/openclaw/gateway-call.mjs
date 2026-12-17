// Core's call of one gateway RPC method (#310, #337). `openclaw gateway call` takes its params only on its command
// line, which macOS shows to every local user; this reads them from stdin instead and calls the same function the CLI
// does, from OpenClaw's public plugin SDK. argv[2]: the openclaw package folder. stdin: {method, params, timeoutMs}.
// stdout: the method's answer as JSON; on failure, {"error": ...} and exit code 1.
import { join } from "node:path";
import { pathToFileURL } from "node:url";

try {
  const chunks = [];
  for await (const chunk of process.stdin) chunks.push(chunk);
  const { method, params, timeoutMs } = JSON.parse(Buffer.concat(chunks).toString("utf8"));
  const sdk = await import(pathToFileURL(join(process.argv[2], "dist", "plugin-sdk", "gateway-runtime.js")).href);
  const options = { timeout: String(timeoutMs ?? 10000), json: true };
  const answer = await sdk.callGatewayFromCli(method, options, params ?? {}, { sharedStateMode: "read-only" });
  process.stdout.write(JSON.stringify(answer));
} catch (error) {
  process.stdout.write(JSON.stringify({ error: error instanceof Error ? error.message : String(error) }));
  process.exitCode = 1;
}
