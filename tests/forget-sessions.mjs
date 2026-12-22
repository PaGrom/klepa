// Forgets every session of a test's gateway, in one process (tests/keptgateway.py): a call of Core's own
// (host/openclaw/gateway-call.mjs) starts Node anew for each. Each is deleted with its transcript; a chat's is then
// reset, or its next turn would carry its last messages (host/sessions.py). argv[2]: the openclaw package folder.
// stdout, last line: the keys that should be gone and are not, as JSON.
import { join } from "node:path";
import { pathToFileURL } from "node:url";

const write = process.stdout.write.bind(process.stdout);
process.stdout.write = (chunk, ...rest) => process.stderr.write(chunk, ...rest);
console.log = console.info = console.debug = console.error;

const sdk = await import(pathToFileURL(join(process.argv[2], "dist", "plugin-sdk", "gateway-runtime.js")).href);
const call = (method, params) =>
  sdk.callGatewayFromCli(method, { timeout: "30000", json: true }, params, { sharedStateMode: "read-only" });
const keys = async () => ((await call("sessions.list", { limit: 1000 })).sessions ?? []).map((session) => session.key);

const before = await keys();
for (const key of before) {
  try {
    await call("sessions.delete", { key, deleteTranscript: true });
  } catch (error) {
    console.error(`${key}: ${error instanceof Error ? error.message : error}`); // an agent's main session stays
  }
}
const left = (await keys()).filter((key) => !key.endsWith(":main"));
const chats = before.filter((key) => key.includes(":telegram:"));
for (const key of chats) await call("sessions.reset", { key, reason: "reset" });
write(`\n${JSON.stringify(left)}\n`, () => process.exit(0));
