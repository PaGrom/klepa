// Core's call of one gateway RPC method (#310, #337). `openclaw gateway call` takes its params only on its command
// line, which macOS shows to every local user; this reads them from stdin instead and calls the same function the CLI
// does, from OpenClaw's public plugin SDK. argv[2]: the openclaw package folder. stdin: {method, params, timeoutMs}.
// stdout: the method's answer as JSON on the last line; on failure, {"error": ...} and exit code 1. Whatever the SDK
// prints goes to stderr, and the process ends once the answer is written, whatever handle is left open.
import { join } from "node:path";
import { pathToFileURL } from "node:url";

const write = process.stdout.write.bind(process.stdout);
process.stdout.write = (chunk, ...rest) => process.stderr.write(chunk, ...rest);
console.log = console.info = console.debug = console.error;

function answer(value, code) {
  write(`\n${JSON.stringify(value)}\n`, () => process.exit(code));
}

try {
  const chunks = [];
  for await (const chunk of process.stdin) chunks.push(chunk);
  const { method, params, timeoutMs } = JSON.parse(Buffer.concat(chunks).toString("utf8"));
  const sdk = await import(pathToFileURL(join(process.argv[2], "dist", "plugin-sdk", "gateway-runtime.js")).href);
  const options = { timeout: String(timeoutMs ?? 10000), json: true };
  answer(await sdk.callGatewayFromCli(method, options, params ?? {}, { sharedStateMode: "read-only" }), 0);
} catch (error) {
  answer({ error: error instanceof Error ? error.message : String(error) }, 1);
}
