// Deletes every session of a test's gateway with its transcript, in one process (tests/keptgateway.py): a call of
// Core's own (host/openclaw/gateway-call.mjs) starts Node anew for each. argv[2]: the openclaw package folder.
// stdout, last line: the keys left, as JSON.
import { join } from "node:path";
import { pathToFileURL } from "node:url";

const write = process.stdout.write.bind(process.stdout);
process.stdout.write = (chunk, ...rest) => process.stderr.write(chunk, ...rest);
console.log = console.info = console.debug = console.error;

const sdk = await import(pathToFileURL(join(process.argv[2], "dist", "plugin-sdk", "gateway-runtime.js")).href);
const call = (method, params) =>
  sdk.callGatewayFromCli(method, { timeout: "30000", json: true }, params, { sharedStateMode: "read-only" });
const keys = async () => ((await call("sessions.list", { limit: 1000 })).sessions ?? []).map((session) => session.key);

for (const key of await keys()) {
  try {
    await call("sessions.delete", { key, deleteTranscript: true });
  } catch (error) {
    console.error(`${key}: ${error instanceof Error ? error.message : error}`); // an agent's main session stays
  }
}
const left = await keys();
write(`\n${JSON.stringify(left)}\n`, () => process.exit(0));
