/**
 * Klepa's adapter plugin for OpenClaw 2026.12.20 (spec 4.4–4.6): the gateway's link to Klepa Core.
 *
 * Every message to Core is one JSON object POSTed to /v1/message on Core's Unix socket, signed with HMAC-SHA256
 * over its exact bytes. Core's answer is signed the same way and echoes (boot_id, seq). A boot is one gateway
 * process, however many times OpenClaw registers the plugin in it.
 *
 * OpenClaw reads the family bot itself (channel mode, the only one since #442), and this plugin stands on its way:
 * - message_received and before_dispatch hand Core every message first; Core answers itself or lets a turn run;
 * - before_prompt_build brings Core's instruction and the turn's tools;
 * - before_agent_run asks Core whether the turn may reach the model;
 * - before_model_request masks what the provider sees; before_tool_call signs the calls of Core's tools;
 * - reply_payload_sending and message_sending let out only what an admitted run or Core wrote;
 * - a background service sends the heartbeat every 5 s, and each second for a while when no Core listens: the hooks
 *   this plugin registered, the SHA-256 of this file, the configuration values Core checks, the model and the runtime.
 *
 * Without Core nothing goes through: before_dispatch then claims nothing, and before_agent_run, which OpenClaw
 * treats as a gate that fails closed, blocks the turn. The plugin never logs what people wrote.
 *
 * The plugin keeps what Core must hear (phase 1b-2b): a message Core did not take is spooled to a file in Core's
 * folder and pushed again, and a run's reply, end and failed send are resent until Core has them.
 */

import { createHash, createHmac, randomBytes, timingSafeEqual } from "node:crypto";
import {
  chmodSync,
  existsSync,
  lstatSync,
  readdirSync,
  readFileSync,
  realpathSync,
  renameSync,
  unlinkSync,
  writeFileSync,
} from "node:fs";
import { createRequire } from "node:module";
import { basename, dirname, isAbsolute, join } from "node:path";
import { connect } from "node:net";
import { fileURLToPath } from "node:url";

export const PLUGIN_ID = "klepa-adapter";
export const HOOKS = [
  "before_dispatch",
  "before_prompt_build",
  "before_agent_run",
  "before_tool_call",
  "reply_payload_sending",
  "message_sending",
] as const;
// OpenClaw reads the family bot itself, and these tell Core what it read and how each run ended.
export const CHANNEL_HOOKS = [
  "message_received",
  "llm_input",
  "agent_end",
  "message_sent",
  "before_message_write", // #494 part C: what OpenClaw stores holds stand-ins (spec 6.4)
  "tool_result_persist",
] as const;
// 1b-6: every notice of OpenClaw's own about a restart or a lost delivery, by its shape. They are
// cancelled before any approval is looked at, so one that lands while a chat is open never reaches the person
// (OpenClaw 2026.12.20: session-restart-resume-failure-*.mjs, bot-message-*.mjs, agent-runner-run-*.mjs).
export const NOTICES: readonly RegExp[] = [
  /^The Gateway restarted, but this run could not resume/,
  /^The Gateway restarted and I couldn't continue your last request/,
  /^I couldn't deliver my reply/,
  /^I couldn\u2019t deliver my reply/,
  /^Follow-up completed, but OpenClaw could not deliver it/,
  /^Resumed after gateway restart/,
];
// #774: under an English promise of a reminder that OpenClaw's own scheduling did not make, OpenClaw puts one of two
// notes as a last paragraph (agent-runner-reminder-guard, with no setting). Klepa's reminders are Core's, so it is
// false. Only its own whole sentences count: other words after "Note:" are the model's. A line of OpenClaw's under the
// note (a usage line, which no setting of Klepa's turns on) would leave it standing. The last two are 2026.12.18's words;
// OpenClaw adds none under a reply that has the first two, which a model may still copy from an older answer.
const REMINDER_NOTE =
  /\n\nNote: (?:I did not schedule a reminder in this turn, so this will not trigger automatically\.|I didn[\u2019']t create a reminder or automation in this turn\. Check whether it already exists before asking me to schedule it\.|This reply won[\u2019']t trigger a reminder on its own\.|OpenClaw didn[\u2019']t create a new reminder or automation\. Check whether one already exists before scheduling another\.)\s*$/;
export const TOOL_PREFIX = "klepa__"; // OpenClaw names an MCP tool <server>__<tool>
export const TOOL_DOMAIN = "klepa-tool-call-v1";
export const HEARTBEAT_MS = 5_000;
// #1248: a Core that is not there is asked each second, so its return is not found out up to 5 s late. 120 times, a
// restart's time, and then every 5 s again. Once it is back, 3 beats more come as soon: Core takes none for the gate
// that came before its own look at the gateway.
export const HEARTBEAT_SOON_MS = 1_000;
export const HEARTBEAT_SOON_TRIES = 120;
export const HEARTBEATS_AFTER_RETURN = 3;
export const REQUEST_TIMEOUT_MS = 5_000;
// #1262: the two calls no turn starts without wait longer: a refused turn costs its person more than seconds. OpenClaw
// gives each of their hooks 15 s, and past them shows words of its own.
export const START_TIMEOUT_MS = 12_000;
export const MAX_ANSWER_BYTES = 64 * 1024;
export const SIGNATURE_HEADER = "x-klepa-signature";
const WARN_EVERY_MS = 60_000;
// A run's reply, end and failed send are resent until Core has them (#287): every 2 s, at most 100, each 10 minutes.
export const RETRY_EVERY_MS = 2_000;
export const RETRY_KEEP = 100;
export const RETRY_FOR_MS = 600_000;
const STALE_TRIES = 3; // new seqs for one message: Core may fail on it for long enough that its seq grows old again
export const SPOOL_PUSH = 10; // spooled messages pushed after each call that went through
export const SPOOL_TRIES = 50; // and those Core refuses among them
// A failed send that names no run (OpenClaw's Telegram reply path) is matched to the run whose reply held its text:
// the last 50 replies of the last 10 minutes, kept in memory only (1b-2b re-review).
export const REPLIES_KEEP = 50;
export const REPLIES_FOR_MS = 600_000;
const SEND_TAKES_MS = 60_000; // a reply is sent at once; with Telegram slow or away, within this
const REPLAY_PREFIX = "replay-"; // Core's name of a replay (turns.py), whose sends OpenClaw names
// OpenClaw's own run after a gateway restart, which resumes an interrupted turn: the source its provenance names
// (2026.12.20: session-restart-resume-*.mjs; a live test holds the shipped code to it)
export const RESTART_SOURCE = "restart";
// OpenClaw shows a blocked turn as "Your message could not be sent: <message> (blocked by klepa-adapter)".
export const UNREACHABLE = "Klepa Core did not answer. Please try again in a few minutes.";
export const NOT_TAKEN = "Klepa could not take that message. Please send it again in a few minutes."; // no text of Core's

type HookName = (typeof HOOKS)[number] | (typeof CHANNEL_HOOKS)[number];
type Json = null | boolean | number | string | Json[] | { [key: string]: Json };
type Answer = Record<string, unknown>;

export interface AdapterConfig {
  socket: string; // Core's Unix socket
  keyFile: string; // the 0600 key both sides sign with
  policy: string[]; // dotted configuration keys whose values every heartbeat reports
  spoolDir?: string; // Core's folder for the messages Core did not take
}

export interface Reply {
  status: number;
  body: Buffer;
  signature: string;
}

export type Post = (socket: string, body: Buffer, signature: string, timeoutMs?: number) => Promise<Reply>;

interface Logger {
  warn(message: string): void;
}

interface Service {
  id: string;
  start(): void;
  stop(): void;
}

export interface PluginApi {
  config?: unknown;
  pluginConfig?: unknown;
  logger: Logger;
  runtime?: { version?: string };
  on(hook: string, handler: (event: never, ctx: never) => unknown): void;
  registerService(service: Service): void;
  registerTool?(tool: Record<string, unknown>): void; // #789: `answer_now`
  registerAgentToolResultMiddleware?(
    handler: (event: Record<string, unknown> | undefined, ctx: { sessionKey?: unknown; runId?: unknown } | undefined) => unknown,
    options: { runtimes: string[] },
  ): void;
  // presses of Core's buttons, by the namespace before the data's first ":" (OpenClaw 2026.10)
  registerInteractiveHandler?(registration: {
    channel: string;
    namespace: string;
    handler: (ctx: never) => unknown;
  }): void;
}

export interface TextReplacement {
  from: RegExp;
  to: string | ((match: string) => string); // OpenClaw hands both to String.prototype.replace (1b-6 live capture)
}

// What the heartbeat lists while the model-request guard is live (the file strip and the masks): Core's gate wants it
// (1b-5). The name is the one OpenClaw 2026.10's text transforms had; since 2026.12 (#485) it is a
// before_model_request hook, proven live by model_call_ended.
export const STRIP_REGISTRATION = "transforms:files";
// 1b-7a: OpenClaw's own Telegram renderer checks every reply's defused text; without it no reply goes out formatted
export const RENDER_REGISTRATION = "render:telegram";
const RENDERER_PATH = "dist/extensions/telegram/api.js"; // in OpenClaw's package, beside openclaw.mjs
const BINDINGS_PATH = "dist/plugin-sdk/conversation-binding-runtime.js"; // `openclaw/plugin-sdk/conversation-binding-runtime`
const SYSTEM_EVENTS_PATH = "dist/plugin-sdk/system-event-runtime.js"; // `openclaw/plugin-sdk/system-event-runtime`
const REACTIONS_MS = 1_500; // what a message may wait for Core to take the reactions before it
const RENDER_WARM_MS = 60_000;
const STRIPPED = "[a file's content: not shown here]";

/** 1b-5: no raw file content reaches the model. Core takes a message's files at dispatch, before
 * OpenClaw reads them, so this is a second guard: OpenClaw inlines a small text file into the turn, and repeats it on
 * one line, quotes escaped, in later turns' context (the live capture). Each rule strips from OpenClaw's `<file name=`
 * opening: to the end marker that carries the opening marker's own id, which a document cannot know; or OpenClaw's
 * note for a file it could not read; or, for OpenClaw's opening with no end marker, to the end of the text: more,
 * never less. A person's own words that only look like a file tag stay whole. */
export const FILE_STRIP: (TextReplacement & { to: string })[] = [
  {
    from: /<file name=[^>]*>\s*<<<EXTERNAL_UNTRUSTED_CONTENT id=\\?"([^"\\\s>]+)\\?">>>[\s\S]*?<<<END_EXTERNAL_UNTRUSTED_CONTENT id=\\?"\1\\?">>>\s*(?:<\/file>)?/g,
    to: STRIPPED,
  },
  { from: /<file name=[^>]*>\s*\[[^\]<>\n]{0,200}\]\s*<\/file>/g, to: STRIPPED },
  { from: /<file name=[^>]*>\s*<<<EXTERNAL_UNTRUSTED_CONTENT id=[\s\S]*$/, to: STRIPPED },
];

export function stripFiles(text: string): string {
  return FILE_STRIP.reduce((next, rule) => next.replace(rule.from, rule.to), text);
}

// The press of an old button whose data was bare (before #273): OpenClaw makes it this text for the model (1b-3).
// A klepa: one comes so too when OpenClaw did not take the press handler: never the model's either.
const BARE_PRESS = /^callback_data: ((?:klepa:)?[0-9a-f]{32})$/;
// What the heartbeat lists once OpenClaw has the press handler: Core's gate wants it.
export const PRESS_REGISTRATION = "interactive:klepa";

/** A press of Core's button (`klepa:<id>`) goes to Core, and never on to the model, whatever Core says:
 *  a press is a moment, not a message, so a press Core missed is not kept; the person presses again (1b-3). */
export function pressHandler(link: CoreLink, warn: (reason: string) => void) {
  return async (ctx: HookFacts | undefined): Promise<{ handled: true }> => {
    const callback = isRecord(ctx?.callback) ? ctx.callback : {};
    try {
      await link.send("press", {
        callback_id: text(ctx?.callbackId),
        data: text(callback.data),
        chat_id: bare(callback.chatId ?? ctx?.conversationId),
        sender_id: text(ctx?.senderId),
        message_id: text(callback.messageId),
        thread_id: text(ctx?.threadId),
      });
    } catch (error) {
      warn(`press: ${why(error)}`);
    }
    return { handled: true };
  };
}

// The fields this plugin reads from a hook's event and context. OpenClaw gives ids as strings; some may be absent.
export interface HookFacts {
  senderId?: unknown;
  chatId?: unknown;
  messageId?: unknown;
  sessionKey?: unknown;
  runId?: unknown;
  trigger?: unknown; // what started a run: "user", or "memory" for OpenClaw's memory flush (#494)
  toolCallId?: unknown;
  toolName?: unknown;
  params?: unknown;
  systemPrompt?: unknown;
  prompt?: unknown;
  payload?: unknown;
  content?: unknown;
  timestamp?: unknown;
  conversationId?: unknown;
  to?: unknown;
  callbackId?: unknown;
  callback?: unknown;
  threadId?: unknown;
  providerUpdate?: unknown;
  metadata?: unknown; // message_received: senderName, senderUsername (1b-6 live capture)
  historyMessages?: unknown;
  messages?: unknown;
  media?: unknown;
  originalMedia?: unknown;
  mediaStagingPending?: unknown;
  success?: unknown;
  error?: unknown;
  inputProvenance?: unknown;
  sessionId?: unknown; // before_model_request (compaction) and model_call_ended (#485)
  requestKind?: unknown; // before_model_request: "turn", or a compaction's, a side question's
  outcome?: unknown;
  requestPayloadBytes?: unknown;
  responseStreamBytes?: unknown;
  timeToFirstByteMs?: unknown;
}

export function sign(key: Buffer, body: Buffer): string {
  return createHmac("sha256", key).update(body).digest("hex");
}

export function signedBy(key: Buffer, body: Buffer, signature: string): boolean {
  const expected = Buffer.from(sign(key, body));
  const given = Buffer.from(signature);
  return given.length === expected.length && timingSafeEqual(given, expected);
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** An id or key as Core expects it: a string, or nothing. */
function text(value: unknown): string | undefined {
  if (typeof value === "string" && value.length > 0) return value;
  if (typeof value === "number" && Number.isSafeInteger(value)) return String(value);
  return undefined;
}

export function readConfig(raw: unknown): AdapterConfig {
  if (!isRecord(raw)) throw new Error("klepa-adapter: the plugin config is missing");
  const { socket, keyFile, policy, mode, spoolDir } = raw;
  if (typeof socket !== "string" || socket === "") throw new Error("klepa-adapter: config.socket is missing");
  if (typeof keyFile !== "string" || keyFile === "") throw new Error("klepa-adapter: config.keyFile is missing");
  if (!Array.isArray(policy) || !policy.every((key) => typeof key === "string" && key !== "")) {
    throw new Error("klepa-adapter: config.policy must list configuration keys");
  }
  // the only mode since #442; a config written before it still says so
  if (mode !== undefined && mode !== "channel") throw new Error("klepa-adapter: config.mode can only be channel");
  if (spoolDir !== undefined && (typeof spoolDir !== "string" || spoolDir === "")) {
    throw new Error("klepa-adapter: config.spoolDir must be a folder");
  }
  const config: AdapterConfig = { socket, keyFile, policy: [...policy] };
  if (spoolDir !== undefined) config.spoolDir = spoolDir;
  return config;
}

/** Core's answer from the raw bytes of one HTTP/1.1 response that ends when Core closes the connection. */
export function parseReply(raw: Buffer): Reply {
  const end = raw.indexOf("\r\n\r\n");
  if (end < 0) throw new Error("Core's answer has no header");
  const lines = raw.subarray(0, end).toString("latin1").split("\r\n");
  const status = /^HTTP\/1\.[01] (\d{3})( |$)/.exec(lines[0] ?? "");
  if (status === null) throw new Error("Core's answer has no status line");
  const headers = new Map<string, string>();
  for (const line of lines.slice(1)) {
    const colon = line.indexOf(":");
    if (colon > 0) headers.set(line.slice(0, colon).trim().toLowerCase(), line.slice(colon + 1).trim());
  }
  if (headers.has("transfer-encoding")) throw new Error("Core's answer is chunked");
  const length = Number(headers.get("content-length"));
  let body = raw.subarray(end + 4);
  if (Number.isSafeInteger(length) && length >= 0) {
    if (body.length < length) throw new Error("Core's answer was cut short");
    body = body.subarray(0, length);
  }
  return { status: Number(status[1]), body: Buffer.from(body), signature: headers.get(SIGNATURE_HEADER) ?? "" };
}

/**
 * One POST over Core's Unix socket, on a raw socket of node:net. OpenClaw routes every node:http and fetch
 * request of its process through the egress proxy, even one that names a socket path; raw sockets are outside
 * that routing, and Core's socket must never be reached through a proxy.
 */
export function postUnix(
  socket: string,
  body: Buffer,
  signature: string,
  timeoutMs: number = REQUEST_TIMEOUT_MS,
): Promise<Reply> {
  return new Promise((resolve, reject) => {
    const conn = connect(socket);
    const chunks: Buffer[] = [];
    let size = 0;
    const timer = setTimeout(() => conn.destroy(new Error("Core did not answer in time")), timeoutMs);
    conn.on("connect", () => {
      const head =
        "POST /v1/message HTTP/1.1\r\nHost: klepa-core\r\nContent-Type: application/json\r\n" +
        `Content-Length: ${body.length}\r\n${SIGNATURE_HEADER}: ${signature}\r\nConnection: close\r\n\r\n`;
      conn.write(Buffer.concat([Buffer.from(head, "latin1"), body]));
    });
    conn.on("data", (chunk: Buffer) => {
      size += chunk.length;
      if (size > MAX_ANSWER_BYTES) {
        conn.destroy(new Error("Core's answer is too large"));
        return;
      }
      chunks.push(chunk);
    });
    conn.on("error", (error) => {
      clearTimeout(timer);
      reject(error);
    });
    conn.on("close", (hadError) => {
      clearTimeout(timer);
      if (hadError) return; // the error handler has rejected already
      try {
        resolve(parseReply(Buffer.concat(chunks)));
      } catch (error) {
        reject(error);
      }
    });
  });
}

/** Whether the call failed because no Core listens: its socket, or the key it makes at its start, is not there. */
export function nobodyThere(error: unknown): boolean {
  const code = isRecord(error) ? error.code : undefined;
  return code === "ENOENT" || code === "ECONNREFUSED";
}

/**
 * JSON as Core writes it canonically: object keys sorted, no spaces. For what Core's tools take, ASCII keys,
 * strings, integers, booleans and lists, this is RFC 8785, and Core's Python writes the same bytes.
 */
export function canonical(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(canonical).join(",")}]`;
  if (isRecord(value)) {
    const keys = Object.keys(value).sort();
    return `{${keys.map((key) => `${JSON.stringify(key)}:${canonical(value[key])}`).join(",")}}`;
  }
  const json = JSON.stringify(value);
  if (json === undefined) throw new Error("a value JSON cannot hold");
  return json;
}

/** The signature of one call of one of Core's tools (spec 4.5): only these parameters, for this call of this turn. */
export function toolSignature(
  key: Buffer,
  runId: string,
  toolCallId: string,
  tool: string,
  params: Record<string, unknown>,
  forwarded = false,
  step?: number,
): string {
  // a call of a turn whose message was someone else's words says so under the signature (v3 phase 1b-2), and a call of
  // a look of the rounds, in which of the run's model requests it was written (#638)
  const more = [...(forwarded ? ["forwarded"] : []), ...(step === undefined ? [] : [`step ${step}`])];
  const lines = [TOOL_DOMAIN, runId, toolCallId, tool, canonical(params), ...more];
  const signed = lines.join("\n");
  return createHmac("sha256", key).update(signed, "utf8").digest("hex");
}

/** One boot of the gateway: its id, and the number of the last message sent. */
export interface Boot {
  id: string;
  seq: number;
}

const BOOT = Symbol.for("klepa-adapter.boot");

export function newBoot(): Boot {
  return { id: randomBytes(12).toString("base64url"), seq: 0 };
}

/**
 * The boot of this process. OpenClaw registers the plugin more than once in a process: a "full" registration,
 * whose before_dispatch and service run, and a "discovery" one, whose turn hooks run. Every message of the process
 * must carry one boot and one sequence, so the boot lives on the process, and a new process is a new boot.
 */
export function processBoot(): Boot {
  const store = globalThis as unknown as Record<symbol, Boot | undefined>;
  store[BOOT] ??= newBoot();
  return store[BOOT];
}

/** Core's signed refusal of a message: it answered, so the message is at fault, or its handling, not the link. */
export class Refused extends Error {
  readonly error: string;

  constructor(status: number, error: unknown) {
    super(`Core refused the message (${status})`);
    this.error = typeof error === "string" ? error : "";
  }
}

export class CoreLink {
  private key: Buffer | undefined;
  private readonly config: AdapterConfig;
  private readonly post: Post;
  private readonly boot: Boot;
  heard: ((answer: Answer) => void) | undefined; // every answer Core gave to a message it took

  constructor(config: AdapterConfig, post: Post = postUnix, boot: Boot = processBoot()) {
    this.config = config;
    this.post = post;
    this.boot = boot;
  }

  get bootId(): string {
    return this.boot.id;
  }

  private signingKey(): Buffer {
    if (this.key === undefined) {
      const key = readFileSync(this.config.keyFile); // read when first needed: Core makes it at its own start
      if (key.length < 32) throw new Error("the adapter key is shorter than 32 bytes");
      this.key = key;
    }
    return this.key;
  }

  /** The signature Core checks on a call of one of its tools. */
  signTool(runId: string, toolCallId: string, tool: string, params: Record<string, unknown>, forwarded = false, step?: number): string {
    return toolSignature(this.signingKey(), runId, toolCallId, tool, params, forwarded, step);
  }

  /** Send one message and return Core's answer, or throw: unsigned, for another message, or refused. */
  async send(type: string, fields: Record<string, Json | undefined>, timeoutMs?: number): Promise<Answer> {
    return this.deliver(this.prepare(type, fields), false, timeoutMs);
  }

  /** One message, signed once: its seq is taken now, so sending it again is the same message, which Core takes once. */
  prepare(type: string, fields: Record<string, Json | undefined>): Signed {
    const key = this.signingKey();
    this.boot.seq += 1;
    const seq = this.boot.seq;
    const body = Buffer.from(JSON.stringify({ ...fields, type, boot_id: this.bootId, seq }), "utf8");
    return { seq, body, signature: sign(key, body) };
  }

  /** Core's answer to a signed message, or throw. Sent `again`, Core's 409 for its own seq says Core has it. */
  async deliver(message: Signed, again = false, timeoutMs?: number): Promise<Answer> {
    const key = this.signingKey();
    const reply = await this.post(this.config.socket, message.body, message.signature, timeoutMs);
    if (!signedBy(key, reply.body, reply.signature)) throw new Error("Core's answer is not signed with the key");
    const answer: unknown = JSON.parse(reply.body.toString("utf8"));
    if (!isRecord(answer) || answer.boot_id !== this.bootId || answer.seq !== message.seq) {
      throw new Error("Core's answer belongs to another message");
    }
    if (again && reply.status === 409 && answer.error === "repeat") return answer; // Core has it; "stale" it never took
    if (reply.status !== 200) throw new Refused(reply.status, answer.error);
    this.heard?.(answer);
    return answer;
  }
}

export interface Signed {
  seq: number;
  body: Buffer;
  signature: string;
}

interface Pending {
  link: CoreLink;
  type: string;
  fields: Record<string, Json | undefined>;
  message: Signed;
  over?: () => boolean; // it is no longer true, and is not sent again
  since: number;
  again?: number; // times it was signed anew, as Core called its seq stale (#303)
}

/**
 * The messages Core must hear of a run, resent until it has them (#287): its reply, its end, a failed send. Each is
 * signed once, so a resend is the same message and Core acts on it once; one Core calls stale it never took, so it goes
 * once more under a new seq. The oldest go first beyond RETRY_KEEP, and none is kept past RETRY_FOR_MS: Core's ledger
 * then tells the person their message was lost. Drops are warned of, with their number (#296).
 */
export class Retries {
  private pending: Pending[] = [];
  private timer: ReturnType<typeof setTimeout> | undefined;
  private flushing: Promise<void> | undefined;
  private readonly warn: (reason: string) => void;
  private readonly now: () => number;
  private readonly timed: boolean;
  private readonly drops = new Map<string, number>(); // by kind
  private readonly droppedAt = new Map<string, number>(); // when a kind's drops were last told

  constructor(warn: (reason: string) => void, now: () => number = Date.now, timed = true) {
    this.warn = warn;
    this.now = now;
    this.timed = timed;
  }

  get size(): number {
    return this.pending.length;
  }

  /** Send once now; a message Core did not take waits for the next try, unless it is `stale`: no longer true. */
  async send(link: CoreLink, type: string, fields: Record<string, Json | undefined>, stale?: () => boolean): Promise<void> {
    const message = link.prepare(type, fields);
    try {
      await link.deliver(message);
    } catch (error) {
      this.warn(`${type}: ${why(error)}, sent again later`);
      this.pending.push({ link, type, fields, message, over: stale, since: this.now() });
      const over = this.pending.splice(0, Math.max(0, this.pending.length - RETRY_KEEP));
      this.dropped(over, `over ${RETRY_KEEP} messages wait for Core`);
      this.arm();
    }
  }

  /** Try every waiting message once, oldest first; one flush at a time. */
  async flush(): Promise<void> {
    this.flushing ??= this.resend().finally(() => {
      this.flushing = undefined;
    });
    return this.flushing;
  }

  private async resend(): Promise<void> {
    const kept: Pending[] = [];
    const late: Pending[] = [];
    for (const item of this.pending.splice(0)) {
      if (item.over?.() === true) continue;
      if (this.now() - item.since > RETRY_FOR_MS) late.push(item);
      else if (!(await this.taken(item))) kept.push(item);
    }
    this.dropped(late, `Core did not take it for ${RETRY_FOR_MS / 60_000} minutes`);
    this.pending.unshift(...kept); // before any that came while these were tried
    this.arm();
  }

  /** Told with their number since the gateway's start: the log takes one line a minute of each kind. */
  private dropped(items: Pending[], reason: string): void {
    for (const { type } of items) this.drops.set(type, (this.drops.get(type) ?? 0) + 1);
    for (const type of new Set(items.map((item) => item.type))) {
      const now = this.now();
      if (now - (this.droppedAt.get(type) ?? -Infinity) < WARN_EVERY_MS) continue;
      this.droppedAt.set(type, now);
      this.warn(`${type}: dropped, ${reason} (${this.drops.get(type)} since the start)`);
    }
  }

  /** Whether the item is done with: Core has it, or it is stale for good. */
  private async taken(item: Pending): Promise<boolean> {
    try {
      await item.link.deliver(item.message, true);
      return true;
    } catch (error) {
      if (!(error instanceof Refused) || error.error !== "stale") return false;
      item.again = (item.again ?? 0) + 1;
      if (item.again > STALE_TRIES) {
        this.dropped([item], "Core calls it stale"); // its boot was replaced: no seq of it passes
        return true;
      }
      item.message = item.link.prepare(item.type, item.fields);
      return this.taken(item);
    }
  }

  private arm(): void {
    if (!this.timed || this.timer !== undefined || this.pending.length === 0) return;
    this.timer = setTimeout(() => {
      this.timer = undefined;
      void this.flush();
    }, RETRY_EVERY_MS);
    this.timer.unref();
  }
}

const RETRIES = Symbol.for("klepa-adapter.retries");

/** One resend queue per process: both registrations' hooks share it. */
export function processRetries(warn: (reason: string) => void): Retries {
  const store = globalThis as unknown as Record<symbol, Retries | undefined>;
  store[RETRIES] ??= new Retries(warn);
  return store[RETRIES];
}

const SPOOL_NAME = /^[0-9-]{1,40}$/;

/** Spool names (`<chat>-<message id>.json`) by their numbers, so message 9 goes before message 10 (#308). */
function byMessage(a: string, b: string): number {
  const [one, two] = [a, b].map((name) => /^(-?\d+)-(\d+)\.json$/.exec(name));
  if (!one || !two) return Number(!one) - Number(!two); // a name not of the plugin's last
  return Number(one[1]) - Number(two[1]) || Number(one[2]) - Number(two[2]);
}

/**
 * The messages Core did not take at before_dispatch, one file each in Core's folder (spec 7, "service
 * down"), named by chat and message id so one message is one file however often it comes. Written whole (a temporary
 * name, then a rename) and readable by Core alone. Pushed again after a call that went through; Core also reads the
 * folder itself, and deletes what it took.
 */
export class Spool {
  private readonly dir: string | undefined;
  private pushing: Promise<number> | undefined;

  constructor(dir: string | undefined) {
    this.dir = dir;
  }

  /** Whether the message was written: one the spool cannot name is not kept, and nobody may be told it was. */
  write(facts: Record<string, Json | undefined>): boolean {
    const name = this.name(facts.chat_id, facts.message_id);
    if (this.dir === undefined || name === undefined) return false;
    const path = join(this.dir, `${name}.json`);
    const temporary = join(this.dir, `.${name}.${randomBytes(6).toString("hex")}.tmp`);
    writeFileSync(temporary, JSON.stringify(facts), { mode: 0o600, flag: "wx" });
    chmodSync(temporary, 0o600);
    renameSync(temporary, path);
    return true;
  }

  /** Push up to SPOOL_PUSH spooled messages, in the order they came; each Core took is deleted. One push at a time.
   * One Core refuses stays for Core's own reading and holds no other (#447); the push then fails, once the others went.
   * SPOOL_TRIES bounds one push whatever is refused: Core reads the folder itself. */
  push(link: CoreLink): Promise<number> {
    this.pushing ??= this.send(link).finally(() => {
      this.pushing = undefined;
    });
    return this.pushing;
  }

  /** The push under way, if any, has finished. */
  async idle(): Promise<void> {
    await this.pushing;
  }

  private async send(link: CoreLink): Promise<number> {
    if (this.dir === undefined) return 0;
    let [taken, tried] = [0, 0];
    let refused: Refused | undefined;
    const names = readdirSync(this.dir).filter((name) => name.endsWith(".json")).sort(byMessage);
    for (const name of names) {
      if (taken >= SPOOL_PUSH || tried >= SPOOL_TRIES) break;
      const path = join(this.dir, name);
      let facts: unknown;
      try {
        facts = JSON.parse(readFileSync(path, "utf8"));
      } catch {
        continue; // Core took it meanwhile, or it is not whole: Core's own reading decides
      }
      if (!isRecord(facts)) continue;
      let answer: Answer;
      tried += 1;
      try {
        answer = await link.send("spooled", { facts: facts as Json });
      } catch (error) {
        if (!(error instanceof Refused)) throw error; // Core is away: the rest waits too
        refused ??= error;
        continue;
      }
      if (answer.ok === true) {
        try {
          unlinkSync(path);
        } catch {}
        taken += 1;
      }
    }
    if (refused !== undefined) throw refused;
    return taken;
  }

  /** Whether the message still waits here for Core. */
  has(chat: unknown, messageId: unknown): boolean {
    const name = this.name(chat, messageId);
    return this.dir !== undefined && name !== undefined && existsSync(join(this.dir, `${name}.json`));
  }

  private name(chat: unknown, messageId: unknown): string | undefined {
    const id = text(chat);
    const message = text(messageId);
    if (id === undefined || message === undefined) return undefined;
    const name = `${id}-${message}`;
    return /^-?\d+$/.test(id) && /^\d+$/.test(message) && SPOOL_NAME.test(name) ? name : undefined;
  }
}

const BRAVES = /^(?:BSA|bsk_)/; // how Brave's own keys begin (searchsetup.py)

interface Wait {
  chat: string;
  since: number; // whole seconds, as Core's own (modules/link.py)
  asked: number;
  until: number;
  late: number;
  pattern: string;
  pressed?: boolean; // of a mailbox only (#880): the person said yes to its server
  form?: string; // of a mailbox: "word", when nobody says what its passwords look like, or "pattern"; "key": below
  thread?: string; // of web search's key (#1238, searchsetup.py): the System tab, where any text may hold it
  everywhere?: boolean; // of the same: there are no tabs, and any text of the chat may hold one of Brave's form
}

/**
 * The chats whose person was asked for a secret (#635), as Core last said. Core takes the secret before anything of it
 * is written; while Core is down the plugin holds the same messages back, so none lands in the spool. Kept in a file
 * of Core's folder, as the gateway may restart with Core down. No file: nobody was asked. One that cannot be read:
 * anybody may have been, and every message is held back until Core answers.
 */
export class Waits {
  private readonly path: string | undefined;

  constructor(dir: string | undefined) {
    this.path = dir === undefined ? undefined : join(dir, "waits.state");
  }

  /** Core's word on the waits; an answer without it changes nothing. */
  keep(said: unknown): void {
    if (this.path === undefined || !isRecord(said) || !Array.isArray(said.chats)) return;
    if (said.chats.length === 0) {
      if (existsSync(this.path)) unlinkSync(this.path);
      return;
    }
    const whole = JSON.stringify({ text: said.text, files: said.files, chats: said.chats });
    try {
      if (readFileSync(this.path, "utf8") === whole) return;
    } catch {} // none yet, or not readable: written anew
    const temporary = join(dirname(this.path), ".waits.tmp");
    writeFileSync(temporary, whole, { mode: 0o600 });
    chmodSync(temporary, 0o600);
    renameSync(temporary, this.path);
  }

  /** What to tell the person of a message Core would have taken as the secret, or of a picture that may show it
   * (#890); undefined for any other. */
  holds(facts: Record<string, Json | undefined>): string | undefined {
    const files = Array.isArray(facts.files) ? facts.files : [];
    const media = facts.media === true || files.length > 0;
    if (this.path === undefined || (typeof facts.text !== "string" && !media)) return undefined;
    let said: { text: string; files: Record<string, unknown>; waits: Wait[] };
    try {
      if (!existsSync(this.path)) return undefined;
      said = Waits.read(JSON.parse(readFileSync(this.path, "utf8")));
    } catch {
      return NOT_TAKEN;
    }
    const words = Waits.unmarked(typeof facts.text === "string" ? facts.text : "");
    for (const wait of said.waits) { // a chat may be asked for a password and for a key at once
      if (wait.chat !== facts.chat_id) continue;
      const held = wait.form === "key" ? Waits.holdsKey(wait, words, facts) : this.heldBy(wait, words, files, media, facts, said);
      if (held === true) return said.text;
      if (typeof held === "string") return held;
    }
    return undefined;
  }

  /** Web search's key: in the System tab a text that has one, elsewhere in the owner's chat only what is nothing but
   * a key of Brave's own form (Core's key_in and claim). */
  private static holdsKey(wait: Wait, words: string, facts: Record<string, Json | undefined>): boolean {
    const sent = Waits.sent(facts.date);
    const plain = Waits.plain(words).trim();
    if (sent < wait.since || sent > wait.late || plain.startsWith("/")) return false;
    try {
      const keys = plain.match(new RegExp(`(?<![A-Za-z0-9_-])${wait.pattern}(?![A-Za-z0-9_-])`, "g")) ?? [];
      if (wait.thread !== undefined && wait.thread === text(facts.thread_id)) return keys.length > 0;
      if (wait.everywhere === true) return keys.some((key) => BRAVES.test(key));
    } catch {
      return true; // a pattern this side cannot read
    }
    return BRAVES.test(plain) && Waits.matches(wait.pattern, plain);
  }

  private heldBy(wait: Wait, words: string, files: Json[], media: boolean, facts: Record<string, Json | undefined>, said: { text: string; files: Record<string, unknown> }): string | undefined {
    if (!media) return Waits.claims(wait, words, facts.date) ? said.text : undefined;
    if (Waits.under(wait, words, facts.date)) return said.text;
    const voice = files.length > 0 && files.every((one) => isRecord(one) && one.kind === "audio"); // a person asks by it
    if (voice || wait.pressed === false || !Waits.isNow(wait, facts.date)) return undefined;
    const kinds = new Set(files.map((one) => (isRecord(one) ? one.kind : undefined)));
    const text = said.files[kinds.size === 1 && (kinds.has("image") || kinds.has("document")) ? String([...kinds][0]) : "other"];
    return typeof text === "string" ? text : said.text;
  }

  /** What OpenClaw saved of a message that is held back: it may show the password, and nobody needs it any more. Only a
   * file straight in its folder of saved files. */
  static drop(files: Json | undefined, warn: (reason: string) => void): void {
    for (const one of Array.isArray(files) ? files : []) {
      const path = isRecord(one) ? one.path : undefined;
      if (typeof path !== "string" || !isAbsolute(path) || basename(dirname(path)) !== "inbound") continue;
      try {
        if (lstatSync(path).isFile()) unlinkSync(path);
      } catch (error) {
        warn(`held file: ${(error as { code?: string }).code ?? "not removed"}`); // never its name
      }
    }
  }

  private static read(kept: unknown): { text: string; files: Record<string, unknown>; waits: Wait[] } {
    if (!isRecord(kept) || typeof kept.text !== "string" || !Array.isArray(kept.chats)) throw new Error("not the waits");
    const waits = kept.chats.map((one: unknown): Wait => {
      if (!isRecord(one) || !Number.isInteger(one.chat) || typeof one.pattern !== "string") throw new Error("not a wait");
      const [since, asked, until, late] = [one.since, one.asked, one.until, one.late].map((at) => {
        if (typeof at !== "number") throw new Error("not a wait");
        return at;
      }) as [number, number, number, number];
      const wait: Wait = { chat: String(one.chat), since, asked, until, late, pattern: one.pattern };
      if (one.form === "key") return { ...wait, form: "key", everywhere: one.everywhere === true, ...(Number.isInteger(one.thread) ? { thread: String(one.thread) } : {}) };
      if (one.pressed === undefined) return wait;
      if (typeof one.pressed !== "boolean" || typeof one.form !== "string") throw new Error("not a wait");
      return { ...wait, pressed: one.pressed, form: one.form };
    });
    return { text: kept.text, files: isRecord(kept.files) ? kept.files : {}, waits };
  }

  private static sent(date: unknown): number {
    return Math.floor((typeof date === "number" ? date : Date.now()) / 1000);
  }

  private static isNow(wait: Wait, date: unknown): boolean {
    const sent = Waits.sent(date);
    return wait.asked <= sent && sent <= wait.until;
  }

  /** The secret itself stands under a picture (Core's _kind_of_file): in the form its service gives, or of letters. */
  private static under(wait: Wait, words: string, date: unknown): boolean {
    const line = Waits.plain(words).replace(/\s+/g, " ").trim();
    const sent = Waits.sent(date);
    if (sent < wait.since || sent > wait.late) return false;
    if (wait.pressed === false && !Waits.isNow(wait, date)) return false;
    if (wait.form === undefined) {
      try {
        return (/^[\x20-\x7e]+$/.test(line) && Waits.matches(wait.pattern, line)) || (!Waits.isNow(wait, date) && Waits.among(wait.pattern, Waits.plain(words), false));
      } catch {
        return true;
      }
    }
    return (wait.form === "pattern" || wait.pressed === false || sent < wait.asked) && Waits.matches(ANY_LETTERS, line);
  }

  /** Core's unmarked(): OpenClaw writes the formatting into the text, and a password copied from a page may be bold. */
  private static unmarked(text: string): string {
    if (text.length > MARKED_CHARS) return text;
    const texts = text.replace(new RegExp(LINK, "g"), "$1").replace(/`{3,}[^\n`]*\n/g, "").replace(/^ *> ?/gm, "");
    const loose = Waits.plain(texts.replace(/[*_~|`]/g, "")).replace(/\s+/g, " ").trim(); // each group may have marks
    if (Waits.matches(ANY_LETTERS, loose)) return loose;
    let bare = text;
    for (let inner = Waits.inside(bare.trim()); inner !== undefined; inner = Waits.inside(bare.trim())) bare = inner;
    return bare;
  }

  private static inside(text: string): string | undefined {
    const lines = text.split("\n");
    if (lines.every((line) => line.startsWith(">"))) return lines.map((line) => line.replace(/^> ?/, "")).join("\n");
    const link = new RegExp(`^${LINK}$`).exec(text);
    if (link !== null) return (link[1] ?? "").replace(/\\([\\[\]])/g, "$1");
    const code = /^(`{3,})[^\n`]*\n(.+?)\n?\1$/s.exec(text) ?? /^(`+)(?!`)(.+?)(?<!`)\1$/s.exec(text);
    if (code !== null) return (code[2] ?? "").trim();
    const [, mark, inner] = /^(\*\*|__|~~|\|\||_)(.+)\1$/s.exec(text) ?? [];
    return mark === undefined || inner?.includes(mark) ? undefined : inner;
  }

  /** As Core's spaced(). */
  private static plain(written: string): string {
    return written.replace(/\p{Cf}/gu, "").replace(/\p{Zs}/gu, " ").replace(/\p{Pd}/gu, "-").replace(/(?!\t)\p{Cc}/gu, "\n");
  }

  /** Core's own rule (Linking._kind and _kind_of_mail), but for a cancel word, which is no secret. */
  private static claims(wait: Wait, written: string, date: unknown): boolean {
    const plain = Waits.plain(written);
    const line = plain.trim();
    const sent = Waits.sent(date);
    const ascii = /^[\x20-\x7e]+$/.test(line);
    const now = Waits.isNow(wait, date);
    const late = wait.since <= sent && sent <= wait.late;
    const one = line.replace(/\s+/g, " "); // an app password of letters may come with any spaces, over two lines too
    const known = () => /^[\x20-\x7e]+$/.test(one) && Waits.matches(wait.pattern, one);
    if (wait.pressed === false) return now && (Waits.isMixed(line) || known());
    // sent before the yes: held back as then, whatever the service's own form is
    if (wait.pressed && wait.since <= sent && sent < wait.asked) return Waits.isMixed(line) || Waits.matches(ANY_LETTERS, one);
    if (wait.form === "word") return now ? Waits.isWord(line) || Waits.holdsMixed(plain) : late && Waits.isMixed(line);
    if (wait.form !== undefined && (!now || known())) return late && known();
    let whole = true; // a pattern this side cannot read: anything may be it
    try {
      whole = (ascii && new RegExp(`^(?:${wait.pattern})$`).test(line)) || Waits.among(wait.pattern, plain, now);
    } catch {}
    if (whole) return late;
    const asOne = wait.form === undefined ? line : one; // the groups of letters may stand in two lines
    const mistyped = /^[\x20-\x7e]+$/.test(asOne) && asOne.length <= MISTYPED_CHARS && !line.includes("?") && !line.startsWith("/");
    return mistyped && now;
  }

  private static matches(pattern: string, line: string): boolean {
    try {
      return new RegExp(`^(?:${pattern})$`).test(line);
    } catch {
      return true; // one this side cannot read: anything may be it
    }
  }

  /** Core's is_word: the whole message could be a password of a form nobody knows. */
  private static isWord(line: string): boolean {
    const word = line.trim();
    if (!/^[\x21-\x7e]{6,64}$/.test(word) || word.startsWith("/")) return false;
    if (/:\/\/|www\.|\S@\S+\.[A-Za-z]{2}/i.test(word)) return false;
    return word.length >= 8 || (/[A-Za-z]/.test(word) && /[0-9]/.test(word));
  }

  private static isMixed(line: string): boolean {
    return Waits.isWord(line) && /[A-Za-z]/.test(line) && /[0-9]/.test(line);
  }

  private static holdsMixed(plain: string): boolean {
    const lines = plain.split(/[\n\u2028\u2029]/).filter((line) => !line.includes("://"));
    return lines.some((line) => [line, ...[":", "="].filter((mark) => line.includes(mark)).map((mark) => line.slice(line.indexOf(mark) + 1))].some(Waits.isMixed));
  }

  /** Core's Field.among: a secret in a text that is more than that. The pattern is one this side can read. */
  private static among(pattern: string, plain: string, anywhere: boolean): boolean {
    const alone = new RegExp(`^(?:${pattern})$`);
    const taken = (value: string) => /^[\x20-\x7e]+$/.test(value.trim()) && alone.test(value.trim());
    const latin = plain.replace(/[^\x00-\x7f]+/g, " ");
    for (const lines of [latin, plain.replace(/\S+/g, (word) => (/^[\x00-\x7f]+$/.test(word) ? word : " "))]) {
      for (const line of lines.split(/[\n\u2028\u2029]/)) {
        const after = [":", "=", " - ", "?"].filter((mark) => line.includes(mark)).map((mark) => line.slice(line.indexOf(mark) + mark.length));
        for (const part of [line, ...after]) {
          if (taken(part) || taken(part.replace(/^[ \t!-/:-@[-`{-~]+|[ \t!-/:-@[-`{-~]+$/g, ""))) return true;
        }
      }
    }
    return anywhere && !plain.includes("?") && new RegExp(`(?<![A-Za-z0-9])(?:${pattern})(?![A-Za-z0-9])`).test(latin);
  }
}

const LINK = "\\[((?:[^\\[\\]\\\\]|\\\\.)*)\\]\\((?:[^()\\\\\\s]|\\\\.)*\\)"; // as OpenClaw writes one
const MARKED_CHARS = 1000; // modules/linkwords.py's
const MISTYPED_CHARS = 100; // modules/link.py's
// Core's LETTERS (modules/mailserver.py): a phone makes the first letter a capital, and any spaces may stand between
const ANY_LETTERS = "[A-Za-z]{4}[ -]{0,3}[A-Za-z]{4}[ -]{0,3}[A-Za-z]{4}[ -]{0,3}[A-Za-z]{4}";

const MESSAGE_CACHE = Symbol.for("openclaw.telegram.messageCacheBuckets"); // OpenClaw 2026.12.20's own name
const AS_SENT = Symbol.for("klepa-adapter.as-sent");
const SECRETS = Symbol.for("klepa-adapter.secrets");
const CACHED = /:(-?\d+):(\d+)$/; // the end of a cached message's key: its chat and its id

const SWEEP_AGAIN_MS = [5_000, 30_000];

/** An entry of that cache. */
interface Cached {
  chat: string;
  id: number;
  key: string;
  message: Record<string, unknown>;
  messages: Map<unknown, unknown>;
  store: { delete(key: string): Promise<unknown> } | undefined;
}

/**
 * What OpenClaw's Telegram plugin itself remembers of a secret (#635). It keeps the last 3000 messages, in its memory
 * and in its database, and gives them to the model as the chat's context. It has no hook for this, so the entries go
 * through its own store. An edit or a reply that quotes the message brings the text back: every later answer of Core
 * sweeps again.
 */
class ChatMemory {
  private readonly warn: (reason: string) => void;
  private again: Cached[] = []; // OpenClaw writes a row a moment after its memory: each is deleted once more, later

  constructor(warn: (reason: string) => void) {
    this.warn = warn;
  }

  /** Forget the message, those before it whose text is part of it (OpenClaw joins what is sent in one go), and the
   * rest of its album: the words stand under one picture, and the album comes under its last one's id. Never
   * throws: the message is handled whatever its cache is. */
  async forget(chat: unknown, messageId: unknown, said: unknown): Promise<void> {
    if (typeof chat !== "string" || typeof messageId !== "string") return;
    const secrets = runSet(SECRETS);
    remember(secrets, `${chat}:${messageId}`);
    try {
      const cached = this.cached().filter((one) => one.chat === chat);
      const mine = cached.filter((one) => one.id <= Number(messageId)).sort((a, b) => b.id - a.id);
      const album = mine[0]?.id === Number(messageId) ? mine[0].message.media_group_id : undefined;
      for (const one of cached) if (album !== undefined && one.message.media_group_id === album) remember(secrets, `${chat}:${one.id}`);
      const bare = (written: string) => written.replace(/[^\p{L}\p{N}]/gu, ""); // `said` has the marks of its formatting
      if (mine[0]?.id !== Number(messageId)) this.warn("OpenClaw's message cache does not hold a message Core took as a secret");
      for (const one of mine) {
        if (one.id === Number(messageId) || (isRecord(one.message.from) && one.message.from.is_bot === true)) continue;
        const part = bare(text(one.message.text) ?? "");
        if (part === "" || typeof said !== "string" || !bare(said).includes(part)) break;
        remember(secrets, `${chat}:${one.id}`);
      }
    } catch (error) {
      this.failed(error);
    }
    for (const wait of SWEEP_AGAIN_MS) setTimeout(() => void this.sweep(), wait).unref(); // Core may be down: no answer sweeps
    await this.sweep();
  }

  /** A waiting message is answered as it was sent (#959). OpenClaw 2026.12.18 puts its text as edited meanwhile into the
   * prompt, which Core never saw: not its check for a secret, nor the match of turn and message. It finds the edit by a
   * mark on the message's entry, so no entry keeps one: those there lose it now, and those to come as they are written.
   * Never throws. */
  asSent(): void {
    const unmark = (node: unknown) => {
      if (isRecord(node)) delete node.editUpdateId;
    };
    try {
      for (const bucket of this.buckets()) {
        const messages = bucket.messages as Map<unknown, unknown> & { [AS_SENT]?: true };
        if (messages[AS_SENT] === true) continue;
        const set = messages.set.bind(messages);
        messages.set = (key, node) => {
          unmark(node);
          set(key, node);
          return messages;
        };
        messages[AS_SENT] = true;
        for (const node of messages.values()) unmark(node);
      }
    } catch (error) {
      this.failed(error);
    }
  }

  /** Never throws: a timer calls it too. */
  async sweep(): Promise<void> {
    const secrets = runSet(SECRETS);
    if (secrets.size === 0) return;
    try {
      const gone = this.cached().filter(({ chat, id, message }) => {
        const quoted = isRecord(message.reply_to_message) ? message.reply_to_message.message_id : undefined;
        return secrets.has(`${chat}:${id}`) || secrets.has(`${chat}:${String(quoted)}`);
      });
      for (const one of gone) one.messages.delete(one.key);
      const rows = [...this.again, ...gone];
      this.again = gone;
      for (const one of rows) await one.store?.delete(one.key).catch((error: unknown) => this.failed(error));
    } catch (error) {
      this.failed(error);
    }
  }

  private failed(error: unknown): void {
    this.warn(`OpenClaw's message cache: ${why(error)}`);
  }

  private buckets(): { messages: Map<unknown, unknown>; persistentStore?: unknown }[] {
    const buckets = (globalThis as unknown as Record<symbol, unknown>)[MESSAGE_CACHE];
    const all: unknown[] = buckets instanceof Map ? [...buckets.values()] : [];
    return all.filter((each): each is { messages: Map<unknown, unknown> } => isRecord(each) && each.messages instanceof Map);
  }

  private cached(): Cached[] {
    const found: Cached[] = [];
    for (const bucket of this.buckets()) {
      const store = bucket.persistentStore as { delete(key: string): Promise<unknown> } | undefined;
      for (const [key, node] of bucket.messages) {
        const at = typeof key === "string" ? CACHED.exec(key) : null;
        if (typeof key !== "string" || at === null || !isRecord(node) || !isRecord(node.sourceMessage)) continue;
        found.push({ chat: at[1] as string, id: Number(at[2]), key, message: node.sourceMessage, messages: bucket.messages, store });
      }
    }
    return found;
  }
}

/** Warn at most once a minute per reason: a Core outage must not flood the gateway's log. */
export function quietLogger(logger: Logger, now: () => number = Date.now): (reason: string) => void {
  const last = new Map<string, number>();
  return (reason) => {
    const at = now();
    if (at - (last.get(reason) ?? -Infinity) >= WARN_EVERY_MS) {
      last.set(reason, at);
      logger.warn(`klepa-adapter: ${reason}`);
    }
  };
}

function why(error: unknown): string {
  return error instanceof Error ? error.message : "unknown error";
}

function turnFacts(event: HookFacts | undefined, ctx: HookFacts | undefined): Record<string, Json | undefined> {
  return {
    run_id: text(ctx?.runId ?? event?.runId),
    chat_id: text(ctx?.chatId ?? event?.chatId),
    sender_id: text(ctx?.senderId ?? event?.senderId),
    session_key: text(ctx?.sessionKey ?? event?.sessionKey),
    trigger: text(ctx?.trigger ?? event?.trigger),
    resumed: resumedRun(ctx) || resumedRun(event) ? true : undefined,
  };
}

/** OpenClaw's own run that resumes a turn a gateway restart cut (the phase-1b-2b live capture). */
function resumedRun(facts: HookFacts | undefined): boolean {
  const provenance = facts?.inputProvenance;
  return isRecord(provenance) && provenance.sourceTool === RESTART_SOURCE;
}

/** What Core learns of a run's prompt, the text of the message it answers: its digest and its length, never the
 * text. Core takes the message it served that text in; the gateway may join two messages in one run. */
function promptFacts(event: HookFacts | undefined): Record<string, Json | undefined> {
  const prompt = event?.prompt;
  if (typeof prompt !== "string") return {};
  return { prompt_sha256: createHash("sha256").update(prompt, "utf8").digest("hex"), prompt_units: prompt.length };
}

// ---- which message a run answers: its prompt is not always the message's text (a forward's header, a mention) ----
const DISPATCHED = Symbol.for("klepa-adapter.dispatched");
const ATTEMPTS = Symbol.for("klepa-adapter.attempts");
const REFUSALS = Symbol.for("klepa-adapter.refusals");
const KEEP_DISPATCHED = 50; // per session; a run may wait long behind another
const DISPATCHED_MS = 3_600_000;
const ANSWERS = Symbol.for("klepa-adapter.answers");
const FORWARD_LINE = /^\[Forwarded from [^\n]*\]$/gm;

/** The runs whose request the provider refused, and its code (#815): agent_end comes before the run's reply. */
function runRefusals(): Map<string, string> {
  const store = globalThis as unknown as Record<symbol, Map<string, string> | undefined>;
  store[REFUSALS] ??= new Map();
  return store[REFUSALS];
}

const LIMITS = Symbol.for("klepa-adapter.limits");

/** The runs that met the account's used-up usage limit, and the seconds until it is back (#1164). */
function runLimits(): Map<string, number> {
  const store = globalThis as unknown as Record<symbol, Map<string, number> | undefined>;
  store[LIMITS] ??= new Map();
  return store[LIMITS];
}

/** The refusal's code, unless OpenClaw itself names another reason of the failure with the reply. */
function refusalOf(runId: string, payload: Record<string, unknown>): string | undefined {
  const named = failureKind(payload.text, payload.failure);
  return named === "request" || named === "other" ? runRefusals().get(runId) : undefined;
}

/** How many attempts OpenClaw made of each run: a prompt is built for each. */
function runAttempts(): Map<string, number> {
  const store = globalThis as unknown as Record<symbol, Map<string, number> | undefined>;
  store[ATTEMPTS] ??= new Map();
  return store[ATTEMPTS];
}

function nextAttempt(runId: string): number {
  const attempts = runAttempts();
  const attempt = (attempts.get(runId) ?? 0) + 1;
  attempts.delete(runId);
  attempts.set(runId, attempt);
  if (attempts.size > KEEP_RUNS) attempts.delete(attempts.keys().next().value as string);
  return attempt;
}

interface Dispatched {
  id: string;
  content: string;
  at: number;
}

/** Per session, the messages that went on to a run of OpenClaw's, oldest first, until their runs. */
function dispatchedMessages(): Map<string, Dispatched[]> {
  const store = globalThis as unknown as Record<symbol, Map<string, Dispatched[]> | undefined>;
  store[DISPATCHED] ??= new Map();
  return store[DISPATCHED];
}

function noteDispatched(sessionKey: unknown, id: unknown, content: unknown): void {
  if (typeof sessionKey !== "string" || typeof id !== "string" || typeof content !== "string") return;
  const sessions = dispatchedMessages();
  const kept = (sessions.get(sessionKey) ?? []).filter((message) => message.id !== id);
  sessions.delete(sessionKey);
  sessions.set(sessionKey, [...kept, { id, content, at: Date.now() }].slice(-KEEP_DISPATCHED));
  if (sessions.size > KEEP_RUNS) sessions.delete(sessions.keys().next().value as string);
}

const TAKEN = Symbol.for("klepa-adapter.taken");

/** #1262: the messages Core took at their dispatch and left to a run of OpenClaw's, by "<session> <message id>": what
 * the dispatch said of each, until its run starts; nothing of one with a file, which Core looked at already. */
function takenMessages(): Map<string, Record<string, Json | undefined> | undefined> {
  const store = globalThis as unknown as Record<symbol, Map<string, Record<string, Json | undefined> | undefined> | undefined>;
  store[TAKEN] ??= new Map();
  return store[TAKEN];
}

/** A text as before_dispatch and a run's prompt both hold it: OpenClaw puts spaces for a mention in the first only. */
function plainWords(value: string): string {
  return value.replace(/(?<![\p{L}\p{N}_])@[a-z0-9_]+/giu, " ").replace(/\s+/g, " ").trim();
}

/** The message a run's prompt is of, if it is one this session dispatched: the prompt is its text, without OpenClaw's
 * headers of forwards, or ends with it on a line of its own. The oldest of one text, the longest of several that fit. It
 * is that run's from then on: a later attempt's prompt may be OpenClaw's own words. */
function takeDispatched(runId: string, sessionKey: unknown, prompt: unknown): string | undefined {
  const store = globalThis as unknown as Record<symbol, Map<string, string> | undefined>;
  const answers = (store[ANSWERS] ??= new Map());
  const known = answers.get(runId);
  if (known !== undefined || typeof sessionKey !== "string" || typeof prompt !== "string") return known;
  const since = Date.now() - DISPATCHED_MS;
  const waiting = (dispatchedMessages().get(sessionKey) ?? []).filter((message) => message.at > since);
  const own = prompt.replace(FORWARD_LINE, "");
  const words = plainWords(own);
  const last = (message: Dispatched) => message.content.trim() !== "" && own.trimEnd().endsWith(`\n${message.content.trim()}`);
  const longest = (one: Dispatched | undefined, two: Dispatched) => (one !== undefined && one.content.length >= two.content.length ? one : two);
  const found = waiting.find((message) => plainWords(message.content) === words) ?? waiting.filter(last).reduce<Dispatched | undefined>(longest, undefined);
  if (runId.startsWith(REPLAY_PREFIX)) return found?.id; // Core knows its message, and this one may be another's
  dispatchedMessages().set(sessionKey, waiting.filter((message) => message !== found));
  if (found === undefined) return undefined;
  answers.set(runId, found.id);
  if (answers.size > KEEP_RUNS) answers.delete(answers.keys().next().value as string);
  return found.id;
}

const FAILURE = Symbol.for("klepa-adapter.failure");
const SPOOLED = Symbol.for("klepa-adapter.spooled");
const SPOOLED_TEXT = Symbol.for("klepa-adapter.spooled-text");
const RUN_FAILURES = Symbol.for("klepa-adapter.run-failures");
// a spooled message's turn may wait behind its session's running turn; past the ledger's ten minutes it is no promise
const SPOOLED_MS = 600_000;

/** #293: per session, the messages of it this plugin spooled (by message id: when), until their turns. */
function spooledSessions(): Map<string, Map<string, number>> {
  const store = globalThis as unknown as Record<symbol, Map<string, Map<string, number>> | undefined>;
  store[SPOOLED] ??= new Map();
  return store[SPOOLED];
}

function noteSpooled(sessionKey: unknown, messageId: unknown): void {
  if (typeof sessionKey !== "string" || typeof messageId !== "string") return;
  const sessions = spooledSessions();
  const marks = sessions.get(sessionKey) ?? new Map<string, number>();
  sessions.delete(sessionKey);
  if (!marks.has(messageId)) marks.set(messageId, Date.now()); // a message dispatched again is one mark
  if (marks.size > KEEP_RUNS) marks.delete(marks.keys().next().value as string);
  sessions.set(sessionKey, marks);
  if (sessions.size > KEEP_RUNS) sessions.delete(sessions.keys().next().value as string);
}

/** The messages the plugin spooled in this session, still due, when a turn of it starts. The turn takes the mark of its own
 * message (`answers`), and hears of no other's; when its message is not known, it takes the oldest, and Core hears of
 * them all and tells which still wait for an answer (#373): a message that got no turn of its own (two joined into one
 * run) leaves its mark behind. */
function takeSpooled(sessionKey: unknown, answers: string | undefined, take = true): string[] {
  if (typeof sessionKey !== "string") return [];
  const sessions = spooledSessions();
  const marks = sessions.get(sessionKey);
  if (marks === undefined) return [];
  for (const [message, at] of marks) if (Date.now() - at >= SPOOLED_MS) marks.delete(message);
  const due = answers === undefined ? [...marks.keys()] : [...marks.keys()].filter((message) => message === answers);
  if (take && due[0] !== undefined) marks.delete(due[0]);
  if (marks.size === 0) sessions.delete(sessionKey);
  return due;
}

/** #334: the failure text Core gave each run, by run id: the owner's differs from a member's. */
const RUN_TOOLS = Symbol.for("klepa-adapter.run-tools");

/** Per run, the tools Core allowed it (#485): OpenClaw 2026.12 shows the model every tool every turn, to keep its
 *  prompt cache, and only refuses a call outside the turn's list itself; the plugin refuses it too. */
function runTools(): Map<string, ReadonlySet<string>> {
  const store = globalThis as unknown as Record<symbol, Map<string, ReadonlySet<string>> | undefined>;
  store[RUN_TOOLS] ??= new Map();
  return store[RUN_TOOLS];
}

const RUN_STEPS = Symbol.for("klepa-adapter.run-steps");

/** Per run whose steps Core wants to know (#638: a look of the rounds), how many model requests its attempt has made:
 *  Core decides by it which calls were written before a stranger's text was there. */
function runSteps(): Map<string, number> {
  const store = globalThis as unknown as Record<symbol, Map<string, number> | undefined>;
  store[RUN_STEPS] ??= new Map();
  return store[RUN_STEPS];
}

// ---- #789: `answer_now`, the model's answer in the same step as its changes --------------------------------------------
// OpenClaw ends a run without another step of the model, and sends a tool's own reply, when every other call of that
// step is terminal (`terminate`). Core marks each answer that was done exactly as asked; only then is its call terminal
// here, and only beside one `answer_now`. Everything else leaves the run as it was: the model reads the results and answers.

export const ANSWER_NOW = "answer_now";
const AS_ASKED = "as_asked"; // Core's mark (host/asked.py)
const STEPS_KEEP = 200;
const STEPS = Symbol.for("klepa-adapter.steps");
// What the model reads under its words, in the same turn or in a later one. It holds whatever came of the step: the
// result is stored as soon as `answer_now` ran, which may be before the other calls did.
export const SAID_IF =
  "The person got these words only if every other answer of this step has as_asked. If one has not, nothing was sent, " +
  "and your answer comes after the results.";
// In the result of a change that went as asked with no answer beside it, once a run: the model's own next steps read it,
// and its earlier turns, all without the tool, would else teach it to answer a step later (tried on 2026-12-25).
export const NEXT_TIME = "It went exactly as asked. Next time call answer_now in the same step: a step less to wait.";
export const NOT_SAID = "Nothing was sent: a step has one answer_now, with words in it. Answer them now.";
// counted in the budget of a person's tools (ANSWER_NOW_TOOL_TOKENS in modules/budget.py)
export const ANSWER_NOW_TOOL = {
  name: ANSWER_NOW,
  label: "answer_now",
  description:
    "Your whole answer, in the same step as the changes or buttons it tells of. Promise only what they hold.",
  parameters: {
    type: "object",
    properties: { text: { type: "string" } },
    required: ["text"],
    additionalProperties: false,
  },
};

/** The calls of the model's steps that hold one `answer_now`, by conversation and call id; both registrations share it. */
function withAnswer(): Set<string> {
  const store = globalThis as unknown as Record<symbol, Set<string> | undefined>;
  store[STEPS] ??= new Set();
  return store[STEPS];
}

const COULD = Symbol.for("klepa-adapter.could-have");
// the tools whose answers Core may mark (CHECKS in host/asked.py): a look beside them keeps every answer back
export const CHANGES = new Set(["plan", "done", "drop", "matter", "remember", "learn_habit", "offer_answers"]);

const callKey = (session: unknown, id: unknown): string => JSON.stringify([String(session), String(id)]);

/** The model's own message, as it is stored before any of its calls runs. A provider may give an id again in a later
 *  step: what was known of it goes, or a change with no `answer_now` beside it would end its run in silence. */
export function noteStep(message: Record<string, unknown>, session: unknown): void {
  if (message.role !== "assistant" || !Array.isArray(message.content)) return;
  const calls = message.content.filter(
    (part): part is Record<string, unknown> => isRecord(part) && part.type === "toolCall",
  );
  const one = calls.filter((call) => call.name === ANSWER_NOW).length === 1;
  // a step of changes alone, with no answer: one beside them could have gone out (NEXT_TIME)
  const could = calls.every((call) => CHANGES.has(coreTool(String(call.name)).slice(TOOL_PREFIX.length)));
  for (const call of calls) {
    const key = callKey(session, call.id);
    withAnswer().delete(key);
    runSet(COULD).delete(key);
    if (one) remember(withAnswer(), key, STEPS_KEEP);
    if (could) remember(runSet(COULD), key, STEPS_KEEP);
  }
}

function doneAsAsked(result: Record<string, unknown>): boolean {
  const first: unknown = Array.isArray(result.content) ? result.content[0] : undefined;
  if (!isRecord(first) || typeof first.text !== "string") return false;
  try {
    const answer: unknown = JSON.parse(first.text);
    return isRecord(answer) && answer[AS_ASKED] === true;
  } catch {
    return false; // a refusal's words
  }
}

/** Each tool's result before OpenClaw looks whether the step ends the run. */
export function toolResult(
  event: Record<string, unknown> | undefined,
  ctx: { sessionKey?: unknown; runId?: unknown } | undefined,
): unknown {
  const result = event?.result;
  if (event === undefined || !isRecord(result)) return undefined;
  const known = withAnswer().has(callKey(ctx?.sessionKey, event.toolCallId));
  if (event.toolName === ANSWER_NOW) {
    // two answers in one step, or a step this plugin did not see: no words leave, and the model answers
    return known ? undefined : { result: { ...result, ...notSaid() } };
  }
  const core = coreTool(String(event.toolName)).startsWith(TOOL_PREFIX);
  if (!core || event.isError === true || !doneAsAsked(result)) return undefined;
  if (known) return { result: { ...result, terminate: true } };
  if (!runSet(COULD).has(callKey(ctx?.sessionKey, event.toolCallId)) || !firstMissed(ctx?.runId)) return undefined;
  return { result: { ...result, content: hinted(result.content as Record<string, unknown>[]) } };
}

/** Core's answer with the hint as its last field: it stays one JSON value, and Core's own part of it stays as written.
 *  `doneAsAsked` has read it: an object with a field in it. */
function hinted([first, ...rest]: Record<string, unknown>[]): Record<string, unknown>[] {
  const answer = String(first?.text).trimEnd().slice(0, -1);
  return [{ ...first, text: `${answer}, "hint": ${JSON.stringify(NEXT_TIME)}}` }, ...rest];
}

const MISSED = Symbol.for("klepa-adapter.missed");

/** Whether this run has the tool and was not told of it yet: a filing or a reminder's words has no such answer. */
function firstMissed(run: unknown): boolean {
  if (typeof run !== "string" || runTools().get(run)?.has(ANSWER_NOW) !== true || runSet(MISSED).has(run)) return false;
  remember(runSet(MISSED), run);
  return true;
}

function notSaid() {
  return { content: [{ type: "text", text: NOT_SAID }], details: { ok: true } };
}

function runFailures(): Map<string, string> {
  const store = globalThis as unknown as Record<symbol, Map<string, string> | undefined>;
  store[RUN_FAILURES] ??= new Map();
  return store[RUN_FAILURES];
}

/** #297: Core's text for a spooled message, from its last heartbeat answer: what the plugin says with Core down. */
export function setSpooledText(text: unknown): void {
  if (typeof text === "string" && text.trim() !== "") failureStore()[SPOOLED_TEXT] = text;
}

/** Core's text for a turn that failed, as Core last sent it: the hooks of both registrations see one. */
function failureStore(): Record<symbol, string | undefined> {
  return globalThis as unknown as Record<symbol, string | undefined>;
}

const PASSED = Symbol.for("klepa-adapter.passed");
const HELD_RUNS = Symbol.for("klepa-adapter.held-runs");
const INSTRUCTED = Symbol.for("klepa-adapter.instructed");
const KEEP_RUNS = 1000;
const SEND_REFUSED = /^Call to 'send\w+' failed! \(4(?!08)\d\d: /; // OpenClaw's words for it; 408 is no refusal
const ONE_MESSAGE_CHARS = 1500; // a reply this short leaves as one message: half of Core's textChunkLimit (reference.py)

function runSet(name: symbol): Set<string> {
  const store = globalThis as unknown as Record<symbol, Set<string> | undefined>;
  store[name] ??= new Set();
  return store[name];
}

const REPLY_TO = Symbol.for("klepa-adapter.reply-to");

/** 1b-7a, F2: the Telegram message each passed run answers, as Core said at turn_start. */
function replyTargets(): Map<string, string> {
  const store = globalThis as unknown as Record<symbol, Map<string, string> | undefined>;
  store[REPLY_TO] ??= new Map();
  return store[REPLY_TO];
}

/** The runs this process let through to the model: only their errors are the model's. */
function passedRuns(): Set<string> {
  return runSet(PASSED);
}

/** The runs whose last attempt never reached the model: what they send is Core's or this plugin's word, no answer. */
function heldRuns(): Set<string> {
  return runSet(HELD_RUNS);
}

/** The runs whose prompt carries Core's instruction: only they may reach the model (spec 10). */
function instructedRuns(): Set<string> {
  return runSet(INSTRUCTED);
}

/** The runs whose message the model is told was forwarded, someone else's words. */
function forwardedRuns(): Set<string> {
  return runSet(FORWARDED);
}

const FORWARDED = Symbol.for("klepa-adapter.forwarded");
const INTERNAL_RUNS = Symbol.for("klepa-adapter.internal");

/** #494 part C: OpenClaw's Workshop reviews Core admitted. They run, and never send. */
function internalRuns(): Set<string> {
  return runSet(INTERNAL_RUNS);
}
const SEEN = Symbol.for("klepa-adapter.seen");
const REPLIES = Symbol.for("klepa-adapter.replies");
const BOUND = Symbol.for("klepa-adapter.bound");
const KEEP_SEEN = 200;

/** A file OpenClaw saved of a message, as Core takes it (1b-5): its path in OpenClaw's media folder. */
interface FileFact {
  path: string;
  content_type?: string;
  kind?: string;
}

interface Seen {
  thread_id?: string;
  update_id?: string;
  media?: boolean;
  files?: FileFact[];
}

/** The message came with a file, a photo, a voice note or a sticker. OpenClaw 2026.12 also gives a
 * reply its quote's media, with no mark a hook sees: Core tells them apart by the raw message (#550). */
function withMedia(event: HookFacts | undefined): boolean {
  const some = (value: unknown) => Array.isArray(value) && value.length > 0;
  return some(event?.media) || some(event?.originalMedia) || event?.mediaStagingPending === true;
}

/** The files OpenClaw saved of a message, in their order (an album is one message: 1b-5's live capture). Core takes
 * each from its path at dispatch, before OpenClaw stages it for a turn, so no model sees the file itself. */
function savedFiles(event: HookFacts | undefined): FileFact[] | undefined {
  const files: FileFact[] = [];
  for (const fact of Array.isArray(event?.media) ? event.media : []) {
    if (!isRecord(fact) || typeof fact.path !== "string" || fact.path === "") continue;
    files.push({
      path: fact.path,
      ...(typeof fact.contentType === "string" ? { content_type: fact.contentType } : {}),
      ...(typeof fact.kind === "string" ? { kind: fact.kind } : {}),
    });
  }
  return files.length > 0 ? files : undefined;
}

/** When this process last bound each tab, "<chat>:topic:<topic>", to its chat's session (#859, `Tabs`). */
function boundTabs(): Map<string, number> {
  const store = globalThis as unknown as Record<symbol, Map<string, number> | undefined>;
  store[BOUND] ??= new Map();
  return store[BOUND];
}

/** What message_received saw of a message, by its id, for before_dispatch, which sees less (the
 * topic, the Telegram update id). Both registrations of a process share it. */
/** A message's key among what message_received saw: Telegram numbers messages per chat. message_received's context
 * names the chat `telegram:<id>`, before_dispatch's `<id>`. */
function seenKey(chat: unknown, messageId: string): string {
  return `${bare(chat) ?? ""}:${messageId}`;
}

interface SentReply {
  at: number;
  runId: string;
  chat: string;
  text: string;
  told?: true; // Core heard how its send went
  failed?: true; // and that it failed
}

/** The last replies of this process's runs, whichever registration of the plugin saw them (memory only). */
function recentReplies(): SentReply[] {
  const store = globalThis as unknown as Record<symbol, SentReply[] | undefined>;
  store[REPLIES] ??= [];
  return store[REPLIES];
}

/** A reply payload without the buttons OpenClaw would draw from it (buttons, interactive, presentation, and the
 *  Telegram part of channelData). */
function withoutControls(payload: Record<string, unknown>): Record<string, unknown> {
  const { buttons: _b, interactive: _i, presentation: _p, ...rest } = payload;
  if (isRecord(rest.channelData)) {
    const { telegram: _t, ...data } = rest.channelData;
    if (Object.keys(data).length > 0) rest.channelData = data;
    else delete rest.channelData;
  }
  return rest;
}

/** The admitted run whose reply in that chat, of the time an approval lives and a little more, is this text, as both
 * send hooks see it: the newest whose send nobody told of. */
function replyByHash(chat: string | undefined, content: string): string | undefined {
  const [hash, since] = [sendHash(content), Date.now() - 2 * REPLIES_FOR_MS];
  const found = recentReplies().findLast(
    (reply) =>
      (chat === undefined || reply.chat === chat) &&
      reply.told !== true &&
      reply.at >= since &&
      passedRuns().has(reply.runId) &&
      sendHash(reply.text) === hash,
  );
  if (found !== undefined) found.told = true;
  return found?.runId;
}

/** The run's only reply so far. */
function onlyReply(runId: string): SentReply | undefined {
  const replies = recentReplies().filter((reply) => reply.runId === runId);
  return replies.length === 1 ? replies[0] : undefined;
}

/** The run's reply of that text failed, or `other`: another reply of it did, and this text is none of those. */
function failedReply(runId: string, content: string | undefined, other = false): SentReply | undefined {
  const replies = recentReplies().filter((reply) => reply.runId === runId);
  const same = replies.filter((reply) => content === undefined || sendHash(reply.text) === sendHash(content));
  return other ? replies.find((reply) => reply.failed === true && !same.includes(reply)) : same[0];
}

/** The run a send was of. OpenClaw names it, or sends a reply to an ordinary text without a name: then the reply in
 * that chat with the text it says, whole, as OpenClaw tells of each send. Replies leave in their order, so of several
 * it is the oldest not told of yet (#355), but one that waits longer than a send takes never left: then the newest.
 * A replay's sends are named, so its reply is another's only when no other fits. */
function replyOf(named: string | undefined, chat: string | undefined, content: string | undefined): string | undefined {
  const replies = recentReplies();
  const now = Date.now();
  while (replies.length > 0 && now - (replies[0]?.at ?? now) > 2 * REPLIES_FOR_MS) replies.shift();
  if (content === undefined) return named;
  const hash = sendHash(content);
  const open = replies.filter(
    (reply) =>
      reply.told !== true &&
      now - reply.at <= REPLIES_FOR_MS &&
      (named === undefined ? reply.chat === chat : reply.runId === named) &&
      sendHash(reply.text) === hash,
  );
  const unnamed = open.filter((reply) => !reply.runId.startsWith(REPLAY_PREFIX));
  const fits = unnamed.length > 0 ? unnamed : open;
  const found = fits.find((reply) => now - reply.at <= SEND_TAKES_MS) ?? fits.at(-1);
  if (found !== undefined) found.told = true;
  return named ?? found?.runId;
}

// OpenClaw's conversation: <chat>, telegram:<chat>, or a topic's <chat>:topic:<topic> (live, the test Klepa's tabs);
// and the shapes its Telegram targets take besides (#331): tg:<chat>, telegram:group:<chat>, <chat>:<topic>
const CONVERSATION = /^(?:(?:telegram|tg):)?(?:group:)?(-?\d+)(?::(?:(?:direct-)?topic:)?(\d+))?$/i;

/** The chat of OpenClaw's conversation id. */
function bare(chat: unknown): string | undefined {
  const id = text(chat);
  if (id === undefined) return undefined;
  return CONVERSATION.exec(id)?.[1] ?? id.replace(/^(?:telegram|tg):/, "");
}

/** The topic of OpenClaw's conversation id, if it names one. */
function topicOf(chat: unknown): string | undefined {
  const id = text(chat);
  return id === undefined ? undefined : CONVERSATION.exec(id)?.[2];
}

/** A hook's chat: its conversation, else the private chat of its session (agent:<agent>:telegram:direct:<chat>...). */
function chatOf(ctx: HookFacts | undefined): string | undefined {
  const chat = bare(ctx?.conversationId);
  if (chat !== undefined) return chat;
  const parts = typeof ctx?.sessionKey === "string" ? ctx.sessionKey.split(":") : [];
  return parts[2] === "telegram" && parts[3] === "direct" ? text(parts[4]) : undefined;
}

function seenMessages(): Map<string, Seen> {
  const store = globalThis as unknown as Record<symbol, Map<string, Seen> | undefined>;
  store[SEEN] ??= new Map();
  return store[SEEN];
}

// OpenClaw tells the model a message was forwarded in one of two ways (the phase-1b live capture): a single forward
// in its runtime-context message, a buffered batch of forwards with a header on each part of the prompt.
const FORWARD_CONTEXT = "Forwarded message context:";
const FORWARD_HEADER = /^\[Forwarded from /m;

/** Whether the model is told this run's message was forwarded. */
export function toldForwarded(prompt: unknown, history: unknown): boolean {
  if (typeof prompt === "string" && FORWARD_HEADER.test(prompt)) return true;
  if (!Array.isArray(history)) return false;
  for (let i = history.length - 1; i >= 0; i -= 1) {
    const message = history[i];
    if (isRecord(message) && message.customType === "openclaw.runtime-context") {
      return typeof message.content === "string" && message.content.includes(FORWARD_CONTEXT);
    }
  }
  return false;
}

/** Remember a run, forgetting the oldest beyond `keep`: a busy gateway never forgets the runs it is still on. */
export function remember(runs: Set<string>, runId: string, keep = KEEP_RUNS): void {
  runs.delete(runId);
  runs.add(runId);
  for (const oldest of runs) {
    if (runs.size <= keep) break;
    runs.delete(oldest);
  }
}

function keepLast<T>(kept: Map<string, T>, key: string, value: T): void {
  kept.delete(key);
  kept.set(key, value);
  if (kept.size > KEEP_RUNS) kept.delete(kept.keys().next().value as string);
}

// OpenClaw wraps a blocked turn's text: "Your message could not be sent: <text> (blocked by <plugin>)" (spike
// report, point 15). The person reads Core's text alone.
const BLOCK_WRAPPER = /^Your message could not be sent: ([\s\S]*?)(?: \(blocked by [\w.-]+\))?$/;

/** What kind of failure ended a turn, without its text. Until 2026.9 OpenClaw's error named the provider and the
 * cause ("HTTP 401"); since 2026.10 it is a fixed sentence of its own for each kind (its assistant-request failure
 * copy), and the real gateway's tests check those sentences at every OpenClaw release. */
/** The error of a run's last assistant message, when the provider's call failed; undefined otherwise. */
export function assistantError(messages: unknown): string | undefined {
  // the hook hands over the whole session: an attempt that added no answer must not read an earlier turn's error
  if (!Array.isArray(messages)) return undefined;
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    const message: unknown = messages[i];
    if (isRecord(message) && message.role === "user") return undefined;
    if (!isRecord(message) || message.role !== "assistant") continue;
    if (message.stopReason !== "error") return undefined;
    return typeof message.errorMessage === "string" ? message.errorMessage : "";
  }
  return undefined;
}

/** The provider's own code of the error `assistantError` found: without one, the last answer is an earlier turn's. */
function assistantErrorCode(messages: unknown): unknown {
  const last = Array.isArray(messages) ? messages.findLast((message) => isRecord(message) && message.role === "assistant") : undefined;
  return isRecord(last) ? last.errorCode : undefined;
}

/** The provider refused the request itself, not its sign-in, its limits or its length (#815): the error's own code, for
 * the owner's alert, never its text. What it dislikes may stand anywhere in the conversation, so every later message of
 * it may be refused too. undefined: the run's last answer is no such refusal. */
export function requestRefusal(messages: unknown): string | undefined {
  const error = assistantError(messages);
  if (error === undefined) return undefined;
  const last = (messages as unknown[]).findLast((message) => isRecord(message) && message.role === "assistant") as Record<string, unknown>;
  // a sign-in, a balance and a limit are refused so too, and no new conversation mends them
  const kind = failureKind(error);
  if (kind !== "request" && !(kind === "other" && last.errorType === "invalid_request_error")) return undefined;
  const code = typeof last.errorCode === "string" && /^[a-z0-9_]{1,64}$/i.test(last.errorCode) ? last.errorCode : "invalid_request";
  return TOO_LONG.test(code) || TOO_LONG.test(error) || ACCOUNT.test(code) ? undefined : code;
}

/** What a failure says of the account's usage limit: the seconds until it is back, 0 when it is used up for a time not
 * told, undefined when it is not used up (#1164). As Core reads it (host/limits.py, `left`). */
export function limitSeconds(error: unknown, code?: unknown): number | undefined {
  const words = typeof error === "string" ? error : "";
  const left = /try again in ~?(\d{1,6}) ?(s|min|h)/i.exec(words);
  const unit = left?.[2]?.toLowerCase();
  const seconds = left === null ? 0 : Math.max(Number(left[1]) * (unit === "h" ? 3600 : unit === "min" ? 60 : 1), 60);
  if (code === "usage_limit_reached" || /\busage_limit_reached\b/i.test(words)) return seconds;
  // the same words for any 429 of ChatGPT's: a provider that is only busy asks for less, or names no time
  return /\busage limit\b|needs a short break/i.test(words) && seconds >= 300 ? seconds : undefined;
}

const ACCOUNT = /api_key|auth|billing|quota|rate_limit|credit/i;
const TOO_LONG = /context[_ ](?:length|window)|prompt is too long|too many tokens/i; // OpenClaw compacts those itself

// OpenClaw 2026.12's own reason for a failed reply (payload.failure.failoverReason, #485), as Core's kinds
const FAILOVER_KINDS: Record<string, string> = {
  auth: "auth",
  auth_permanent: "auth",
  session_expired: "auth",
  billing: "billing",
  rate_limit: "rate_limit",
  overloaded: "provider",
  server_error: "provider",
  route_unavailable: "provider",
  timeout: "timeout",
  context_overflow: "context",
  format: "request",
  model_not_found: "model",
};

export function failureKind(error: unknown, failure?: unknown): string {
  const reason = isRecord(failure) && typeof failure.failoverReason === "string" ? failure.failoverReason : undefined;
  const known = reason !== undefined && Object.hasOwn(FAILOVER_KINDS, reason) ? FAILOVER_KINDS[reason] : undefined;
  if (known !== undefined) return known;
  const text = typeof error === "string" ? error : "";
  // a provider's raw error, as a failed job's last assistant message holds it, starts with its HTTP status (1b-4)
  const status = /^(?:HTTP )?([1-5]\d\d)\b/.exec(text.trim())?.[1];
  if (status === "401" || status === "403") return "auth";
  if (status === "402") return "billing";
  if (status === "429") return "rate_limit";
  if (status === "400" || status === "422") {  // #815: some providers say so of an empty balance or a spent limit too
    if (/credit balance|billing|insufficient_quota/i.test(text)) return "billing";
    if (/usage limit|rate limit|quota/i.test(text)) return "rate_limit";
    if (/api key|authentication/i.test(text)) return "auth";
    return TOO_LONG.test(text) ? "context" : "request";
  }
  if (status !== undefined && status.startsWith("5")) return "provider";
  // auth: the owner must log in again (a refused, scope-less or expired token)
  const auth = /HTTP 401|HTTP 403|authentication|Couldn't sign in to the AI service|isn't accepting your login/i;
  const access = /doesn't have the access OpenClaw needs|Your AI session expired|couldn[’']t sign in to the (?:model provider|AI service)/i;
  if (auth.test(text) || access.test(text)) return "auth";
  // kinds that tell the owner what to do (the final review of 2a): the account, the conversation, the disk, the model
  if (/reported a billing problem|HTTP 402/i.test(text)) return "billing";
  if (/couldn't accept this conversation|more information than the model can accept/i.test(text)) return "context";
  if (/couldn't accept this request|^LLM request rejected/i.test(text)) return TOO_LONG.test(text) ? "context" : "request";
  if (/couldn't save your conversation|permission to save your conversation/i.test(text)) return "storage";
  if (/This model was not found/i.test(text)) return "model";
  if (/HTTP 429|(?:rate|usage)[ _]limit|needs a short break|is limiting requests/i.test(text)) return "rate_limit";
  if (/timed? ?out|took too long/i.test(text)) return "timeout";
  const provider = /HTTP 5\d\d|The AI service is (?:busy|having trouble|temporarily overloaded)|is at capacity|Couldn't (?:reach|connect to) the AI/;
  if (provider.test(text)) return "provider";
  return "other";
}

const TOOLS_ONLY = "Only Klepa's own tools may run.";

// #494 part C (spec 5.2): besides Core's tools, a run's list from Core may name OpenClaw's memory tools, its file
// tools (no run is given one since #1031) and Skill Workshop actions ("skill_workshop:<action>"). Their paths are held to the
// member's notes: OpenClaw's own fence is the whole workspace.
const MEMORY_NOTE = /^(?:\.\/)?memory\/[^/]+\.md$/;
const MEMORY_FILE = /^(?:\.\/)?(?:MEMORY\.md|memory\/[^/]+\.md)$/;
const SKILL = "skill_workshop";
const PATCH_FILE = /^\*\*\* (?:(?:Add|Update|Delete) File|Move to): (.*)$/;

function isNote(path: unknown, shape: RegExp): boolean {
  return typeof path === "string" && shape.test(path) && !path.split("/").includes("..");
}

/** Every path a tool call names, under any of the names OpenClaw's file tools use. */
function pathsOf(params: Record<string, unknown>): unknown[] {
  return ["path", "file_path", "filePath"].filter((key) => key in params).map((key) => params[key]);
}

function patchPaths(input: unknown): string[] {
  if (typeof input !== "string") return [];
  return input.split(/\r?\n/).flatMap((line) => {
    const found = PATCH_FILE.exec(line.trim());
    return found ? [found[1]!.trim()] : [];
  });
}

/** Whether a run whose list from Core is `allowed` may call `name` with `params`. */
export function toolAllowed(name: string, params: unknown, allowed: ReadonlySet<string>): boolean {
  const given = isRecord(params) ? params : {};
  if (name === SKILL) return typeof given.action === "string" && allowed.has(`${SKILL}:${given.action}`);
  if (!allowed.has(name)) return false;
  switch (name) {
    case "memory_get":
    case "read": {
      const paths = pathsOf(given);
      return paths.length > 0 && paths.every((path) => isNote(path, MEMORY_FILE));
    }
    case "write":
    case "edit": {
      const paths = pathsOf(given);
      return paths.length > 0 && paths.every((path) => isNote(path, MEMORY_NOTE));
    }
    case "apply_patch": {
      const paths = patchPaths(given.input);
      return paths.length > 0 && paths.every((path) => isNote(path, MEMORY_NOTE));
    }
    case ANSWER_NOW:
    case NOTES_SEARCH:  // before_tool_call asks Core, and pins its corpus (pinnedParams)
    case WEB_SEARCH:  // Core is asked about each query (before_tool_call)
      return true;
    default:
      return name.startsWith(TOOL_PREFIX);
  }
}

const NOTES_SEARCH = "memory_search";
const PINNED_CORPUS = new Set([NOTES_SEARCH, "memory_get"]);

/** #518: the member's notes only, never sessions or a wiki should one be turned on; with no corpus OpenClaw searches
 * every source it indexes, so the corpus is always set, not checked. */
export function pinnedParams(name: string, params: unknown): Record<string, unknown> | undefined {
  return PINNED_CORPUS.has(name) ? { ...(isRecord(params) ? params : {}), corpus: "memory" } : undefined;
}

// #63: OpenClaw's own web search. Core checks each query before it leaves; what it finds is never stored.
const WEB_SEARCH = "web_search";
const FOUND_CHARS = 200_000; // far more than the model is given; a cut one would be read as nothing
const MAX_RESULTS = 5;
const FRESHNESS = new Set(["day", "week", "month", "year"]);
const UNCHECKED = "Klepa could not check this search, so it was not made.";

/** The options a search may carry: free text could leave past Core's check in any other. OpenClaw lays what a hook
 *  returns over the model's own, so an unwanted one is returned as undefined, not left out. */
export function searchParams(params: unknown): Record<string, unknown> {
  const given = isRecord(params) ? params : {};
  const letters = (value: unknown) => (typeof value === "string" && /^[A-Za-z]{2}$/.test(value) ? value : undefined);
  const { query, count, freshness } = given;
  return {
    ...Object.fromEntries(Object.keys(given).map((key) => [key, undefined])),
    query: typeof query === "string" ? query : undefined,
    count: typeof count === "number" && Number.isInteger(count) && count > 0 ? Math.min(count, MAX_RESULTS) : undefined,
    country: letters(given.country)?.toUpperCase(),
    language: letters(given.language)?.toLowerCase(),
    freshness: typeof freshness === "string" && FRESHNESS.has(freshness) ? freshness : undefined,
  };
}

type Verdict = { block: true; blockReason: string } | { block?: undefined; params: Record<string, unknown> } | undefined;

/** Core's word on one search. Anything but its plain yes, its silence too, keeps it from being made. */
async function askCore(
  link: CoreLink, warn: (reason: string) => void, kind: string, runId: string, toolCallId: string | undefined,
  facts: Record<string, unknown>, params: Record<string, unknown>,
): Promise<Verdict> {
  if (toolCallId === undefined) return { block: true, blockReason: UNCHECKED };
  try {
    const answer = await link.send(kind, { run_id: runId, tool_call_id: toolCallId, ...facts });
    if (answer.allow === true) return { params };
    return { block: true, blockReason: typeof answer.reason === "string" && answer.reason ? answer.reason : UNCHECKED };
  } catch (error) {
    warn(`${kind}: ${why(error)}`);
    return { block: true, blockReason: UNCHECKED };
  }
}

/** What a search of a look brought goes to Core before the model reads it (#638): Core holds the look's message against
 *  it. Without it Core lets nothing out that rests on it. */
export async function tellFound(
  link: CoreLink, warn: (reason: string) => void, event: Record<string, unknown> | undefined,
  ctx: { runId?: unknown } | undefined,
): Promise<void> {
  const runId = ctx?.runId;
  const result = event?.result;
  if (event?.toolName !== WEB_SEARCH || event.isError === true || typeof runId !== "string") return;
  if (!runSteps().has(runId) || !isRecord(result) || !Array.isArray(result.content)) return;
  const found = result.content
    .map((part: unknown) => (isRecord(part) && typeof part.text === "string" ? part.text : ""))
    .join("\n");
  if (found.length > FOUND_CHARS) return warn("web_found: too long");
  try {
    await link.send("web_found", { run_id: runId, text: found });
  } catch (error) {
    warn(`web_found: ${why(error)}`);
  }
}

/** Only a search waits for Core; every other call is answered at once. */
interface BeforeToolCall {
  (event: HookFacts & { toolName: typeof WEB_SEARCH | typeof NOTES_SEARCH }, ctx: HookFacts | undefined): Promise<Verdict>;
  (event: HookFacts | undefined, ctx: HookFacts | undefined): Verdict;
}

/** The tool names OpenClaw is told of: a Workshop action's qualifier is the adapter's alone. Each of Core's with its
 *  later names (`coreTool`), for OpenClaw refuses every name that is not here. */
function toolNames(tools: string[]): string[] {
  const names = new Set(tools.map((tool) => tool.split(":", 1)[0]!));
  return [...names].flatMap((name) => (name.startsWith(TOOL_PREFIX) ? [name, `${name}-*`] : [name]));
}

/** Core's own name of a tool (#766). OpenClaw no longer trusts the saved names of MCP tools once a conversation has
 *  another owner, model or provider than at its last turn: it keeps `klepa__search` as a dead entry and offers the
 *  tool as `klepa__search-2`, then `-3`. None of Core's own names ends so. */
export function coreTool(name: string): string {
  return name.startsWith(TOOL_PREFIX) ? name.replace(LATER, "") : name;
}
const LATER = /(?:-\d+)+$/;

const DEAD_ENTRY = "This saved tool name is no longer available"; // how OpenClaw describes a name it keeps as dead
const NOT_IN_TURN = "is not available in this turn"; // and what it answers a call of a tool the turn does not have

/** The tools a provider's request offers the model, without OpenClaw's dead entries; undefined for a list in a form
 *  that is not known here. */
export function offeredTools(payload: unknown): string[] | undefined {
  const top = isRecord(payload) ? payload : {};
  const listed = top.tools ?? (isRecord(top.config) ? top.config.tools : undefined);
  if (!Array.isArray(listed) || listed.length === 0) return [];
  const entries = listed.flatMap((tool) => {
    if (!isRecord(tool)) return [];
    if (Array.isArray(tool.functionDeclarations)) return tool.functionDeclarations.filter(isRecord);
    return [isRecord(tool.function) ? tool.function : tool];
  });
  const named = entries.flatMap((entry) => {
    const name = text(entry.name);
    return name === undefined ? [] : [{ name, dead: String(entry.description ?? "").startsWith(DEAD_ENTRY) }];
  });
  return named.length === 0 ? undefined : named.filter((entry) => !entry.dead).map((entry) => entry.name);
}

/** Core's tools a run may use and is not offered, and those it is offered under a later name alone. A request with no
 *  tools at all says nothing: OpenClaw makes such ones itself. Null for a list whose names tell nothing. */
export function toolTrouble(
  payload: unknown,
  allowed: ReadonlySet<string>,
): { missing: string[]; renamed: string[] } | null {
  const cores = [...allowed].filter((name) => name.startsWith(TOOL_PREFIX));
  const offered = offeredTools(payload);
  if (cores.length === 0 || offered?.length === 0) return { missing: [], renamed: [] };
  // a provider may put something before a name; a list with no name Core knows is of another form
  if (offered === undefined || !offered.some((name) => name.includes(TOOL_PREFIX) || allowed.has(name))) return null;
  const own = (tool: string) => offered.some((name) => name.endsWith(tool));
  const later = (tool: string) => offered.some((name) => name.replace(LATER, "").endsWith(tool));
  return {
    missing: cores.filter((tool) => !own(tool) && !later(tool)),
    renamed: cores.filter((tool) => !own(tool) && later(tool)),
  };
}

const REFUSAL = /^\s*(klepa__[a-z_]+(?:-\d+)*) is not available in this turn\. Do not retry \1\.\s*$/;

/** A request in which each refusal of a tool's old name, since the person's last message, says the name it has now. The
 *  model calls the names it knows from Klepa's instruction first, and OpenClaw's own words, "do not retry", made it tell
 *  the person that the search does not work (a real model, 2026-12-23). Only a tool's result that is this refusal and
 *  nothing else is changed: never the model's words, whose thinking is signed, nor the person's, nor an earlier turn's,
 *  whose call nobody wants any more. The same object when nothing changed. */
export function sayLaterNames(payload: unknown): unknown {
  if (!isRecord(payload)) return payload;
  const where = Array.isArray(payload.messages) ? "messages" : "input"; // OpenAI's Responses have their items there
  const said = payload[where];
  if (!Array.isArray(said)) return payload;
  const newest = new Map<string, string>();
  const number = (name: string) => Number(/-(\d+)$/.exec(name)?.[1] ?? 0);
  for (const name of offeredTools(payload) ?? []) {
    const known = newest.get(coreTool(name));
    if (known === undefined || number(name) > number(known)) newest.set(coreTool(name), name);
  }
  const renamed = (text: string): string => {
    const old = REFUSAL.exec(text)?.[1];
    const now = old === undefined ? undefined : newest.get(coreTool(old));
    if (now === undefined || now === old) return text; // other words, a tool that is gone, or one refused for good
    return `${old} is called ${now} now. Call ${now} at once, with the same parameters; the person need not know.`;
  };
  const result = (value: unknown): unknown => {
    if (typeof value === "string") return renamed(value);
    if (!Array.isArray(value)) return value;
    const parts = value.map((part) => {
      const text = isRecord(part) && typeof part.text === "string" ? renamed(part.text) : undefined;
      return text === undefined || text === (part as Record<string, unknown>).text ? part : { ...part, text };
    });
    return parts.some((part, i) => part !== value[i]) ? parts : value;
  };
  const items = [...said];
  let changed = false;
  for (let i = items.length - 1; i >= 0; i -= 1) {
    const item: unknown = items[i];
    if (!isRecord(item)) continue;
    let next: Record<string, unknown> = item;
    const blocks = Array.isArray(item.content) ? item.content : [];
    const isResult = (block: unknown) => isRecord(block) && block.type === "tool_result";
    if (item.role === "tool") next = { ...item, content: result(item.content) };
    else if (item.type === "function_call_output") next = { ...item, output: result(item.output) };
    else if (blocks.some(isResult)) {  // Anthropic's: a tool's result comes in a user message
      const content = blocks.map((block) => (isResult(block) ? { ...block, content: result(block.content) } : block));
      next = { ...item, content: content.map((block, n) => (block.content === blocks[n].content ? blocks[n] : block)) };
    } else if (item.role === "user") break; // the person's message: what stands before it is an earlier turn's
    if (JSON.stringify(next) === JSON.stringify(item)) continue;
    items[i] = next;
    changed = true;
  }
  return changed ? { ...payload, [where]: items } : payload;
}

/** Core's tools whose call OpenClaw refused as not in the turn, since the person's last message. The hook hands over
 *  the whole session: an earlier turn's refusal is not this one's. */
export function refusedTools(messages: unknown): string[] {
  const refused = new Set<string>();
  for (let i = Array.isArray(messages) ? messages.length - 1 : -1; i >= 0; i -= 1) {
    const message: unknown = (messages as unknown[])[i];
    if (!isRecord(message)) continue;
    if (message.role === "user") break;
    const name = text(message.toolName);
    if (message.role !== "toolResult" || name === undefined || !name.startsWith(TOOL_PREFIX)) continue;
    if (JSON.stringify(message.content ?? "").includes(NOT_IN_TURN)) refused.add(name);
  }
  return [...refused];
}

const RUN_TROUBLE = Symbol.for("klepa-adapter.run-trouble");

/** Per run, Core's tools that were missing in a request of it, and those under a later name (#766). */
function runTrouble(): Map<string, { missing: Set<string>; renamed: Set<string> }> {
  const store = globalThis as unknown as Record<symbol, ReturnType<typeof runTrouble> | undefined>;
  store[RUN_TROUBLE] ??= new Map();
  return store[RUN_TROUBLE];
}

function noteTrouble(runId: string, missing: string[], renamed: string[]): void {
  if (missing.length === 0 && renamed.length === 0) return;
  const known = runTrouble().get(runId) ?? { missing: new Set<string>(), renamed: new Set<string>() };
  for (const name of missing) known.missing.add(name);
  for (const name of renamed) known.renamed.add(name);
  runTrouble().set(runId, known);
  if (runTrouble().size > KEEP_RUNS) runTrouble().delete(runTrouble().keys().next().value as string);
}
const UNSIGNED = "Klepa could not sign this call.";

// ---- masks (1b-6): what the model provider never sees ------------------------------------------------------------

/** One member as Core's heartbeat answer gives it (host/masks.py). */
export interface MaskRow {
  id: string;
  stand_in: string;
  name: string;
  last_name: string;
  username: string;
  // #494: the last names and usernames the member was read with before, newest first: text stored under one of them
  // (OpenClaw's memory, learned skills) still masks and unmasks
  last_names?: string[];
  usernames?: string[];
}

const MASKER = Symbol.for("klepa-adapter.mask");
const EDGE_BEFORE = "(?<![\\p{L}\\p{N}_])"; // a letter boundary for any script: JS's \b knows ASCII alone
const EDGE_AFTER = "(?![\\p{L}\\p{N}_])";
const STEM_FROM = 5; // a last name this long or longer is matched by its stem, which Russian declension keeps
const ENDING = "\\p{L}{0,3}";
// after a stand-in, which is Latin with a number: an English or German s, a Serbian case ending, or one of another script.
// Not the Russian and Ukrainian words for "not" and "no" (U+043D, a vowel, and U+0442), in either case: with the space
// before them lost, they would go unseen
const DECLINED = `(?:s|[aeiu]|[oe]m|ov[aeiu]|(?![\\u043d\\u041d][\\u0435\\u0415\\u0438\\u0418\\u0456\\u0406][\\u0442\\u0422]?${EDGE_AFTER})(?:(?!\\p{Script=Latin})\\p{L}){0,3})`;

const PATTERNS = new Map<string, RegExp>();

/** A pattern made once: the masks look through every text of every request (#349). */
function pattern(source: string, flags: string): RegExp {
  const key = `${flags}/${source}`;
  const known = PATTERNS.get(key) ?? new RegExp(source, flags);
  PATTERNS.set(key, known);
  known.lastIndex = 0;
  return known;
}

function escaped(literal: string): string {
  return literal.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function isMaskRow(row: unknown): row is MaskRow {
  return (
    isRecord(row) &&
    ["id", "stand_in", "name", "last_name", "username"].every((key) => typeof row[key] === "string") &&
    /^\d+$/.test(row.id as string) &&
    /^member\d+$/.test(row.stand_in as string)
  );
}

/** A row with any malformed list of past forms dropped: the member is still masked by what is well formed. */
function withPastForms(row: MaskRow): MaskRow {
  const { last_names, usernames, ...rest } = row;
  return {
    ...rest,
    ...(isStrings(last_names) ? { last_names } : {}),
    ...(isStrings(usernames) ? { usernames } : {}),
  };
}

function isStrings(value: unknown): value is string[] {
  return Array.isArray(value) && value.every((item) => typeof item === "string");
}

/** A member's last names: the current one, then each one read before. */
function lastNames(row: MaskRow): string[] {
  return [row.last_name, ...(row.last_names ?? [])].map((name) => name.trim()).filter((name) => name !== "");
}

/** A last name's pattern: its stem and a declined ending when it is long enough, else the whole name. */
function lastNamePattern(last: string): RegExp {
  const stem = [...last].length >= STEM_FROM ? escaped([...last].slice(0, -1).join("")) + ENDING : escaped(last);
  return pattern(EDGE_BEFORE + stem + EDGE_AFTER, "giu");
}

/** Masks members' Telegram ids, usernames and last names in every model request, and maps them back on the way out
 * (spec §6, §13: first names go through). Core's table comes with each heartbeat answer; message_received adds the
 * name and username a member has in Telegram right now. Until a table came, no turn runs (the gate). */
export class Masker {
  private rows: MaskRow[] | undefined;
  private readonly names = new Map<string, string>(); // a member's Telegram name of two words or more -> Klepa's
  private readonly usernames = new Map<string, string>(); // a member's username, lower case -> its stand-in

  setTable(rows: unknown): void {
    if (!Array.isArray(rows)) return;
    this.rows = rows.filter(isMaskRow).map(withPastForms);
  }

  hasTable(): boolean {
    return this.rows !== undefined;
  }

  /** What message_received saw of a sender: only a member's counts. */
  seen(senderId: unknown, senderName: unknown, senderUsername: unknown): void {
    const row = this.rows?.find((entry) => entry.id === text(senderId));
    if (row === undefined) return;
    const name = typeof senderName === "string" ? senderName.trim() : "";
    if (/\s/.test(name) && name !== row.name) this.names.set(name, row.name);
    const username = typeof senderUsername === "string" ? senderUsername.trim().toLowerCase() : "";
    if (username !== "") this.usernames.set(username, userOf(row));
  }

  /** The username message_received saw of a member Core has none for. */
  private liveUsername(row: MaskRow): string {
    for (const [username, standIn] of this.usernames) if (standIn === userOf(row)) return username;
    return "";
  }

  mask(value: string): string {
    const rows = this.rows ?? [];
    let next = value;
    for (const [name, klepa] of [...this.names].sort((a, b) => b[0].length - a[0].length)) {
      next = next.replace(pattern(EDGE_BEFORE + escaped(name) + EDGE_AFTER, "gu"), klepa);
    }
    // every member's current last name first, then the ones read before; a past one that is another member's current
    // name is left out (review of #507: a daughter's maiden name is her mother's name): each one's pattern takes the
    // other. One that only resembles it is masked, or nothing else would cover it (#709)
    const current = rows.map((row) => row.last_name.trim()).filter((last) => last !== "");
    for (const row of rows) if (row.last_name.trim() !== "") next = next.replace(lastNamePattern(row.last_name.trim()), surnameOf(row));
    for (const row of rows) {
      for (const last of (row.last_names ?? []).map((name) => name.trim())) {
        const same = (name: string) => name.search(lastNamePattern(last)) >= 0 && last.search(lastNamePattern(name)) >= 0;
        if (last === "" || current.some(same)) continue;
        next = next.replace(lastNamePattern(last), surnameOf(row));
      }
    }
    // usernames: what message_received saw, then past ones, then current ones, each later one winning; of two past ones
    // the first, as Core lists who left after the current members (#709)
    const usernames = new Map(this.usernames);
    const currentUsernames = new Set(rows.map((row) => row.username.trim().toLowerCase()).filter((name) => name !== ""));
    const past = new Set<string>();
    for (const row of rows) {
      for (const username of (row.usernames ?? []).map((name) => name.trim().toLowerCase())) {
        const live = this.usernames.get(username);
        if (username === "" || currentUsernames.has(username) || (live !== undefined && live !== userOf(row))) continue;
        if (past.has(username)) continue;
        past.add(username);
        usernames.set(username, userOf(row));
      }
    }
    for (const row of rows) if (row.username.trim() !== "") usernames.set(row.username.trim().toLowerCase(), userOf(row));
    for (const [username, standIn] of usernames) {
      // after an @ anywhere; bare only as a username field (OpenClaw's sender JSON, escaped or not): a username may
      // be an everyday word (final review, finding 4)
      const name = escaped(username);
      next = next.replace(pattern("(?<![\\p{L}\\p{N}_@.])@" + name + EDGE_AFTER, "giu"), `@${standIn}`);
      // a link to them: t.me/<name>, t.me/s/<name>, tg://resolve?domain=<name>, <name>.t.me
      next = next.replace(pattern("(?<=\\b(?:t|telegram)\\.(?:me|dog)/(?:s/)?|\\bdomain=)" + name + EDGE_AFTER, "giu"), standIn);
      next = next.replace(pattern(EDGE_BEFORE + name + "(?=\\.t\\.me(?![\\p{L}\\p{N}_]))", "giu"), standIn);
      const field = '(username(?:\\\\)*"\\s*:\\s*(?:\\\\)*")' + name + '(?=(?:\\\\)*")';
      next = next.replace(pattern(field, "giu"), `$1${standIn}`);
    }
    // all of them in one go, and never inside a stand-in: one after the other, the id 1 became `member2`, and then the
    // id 2 was found in that, `membermember3` (#815). A text may come twice too: stored masked, it is in the next request
    const ids = new Map(rows.map((row) => [row.id, row.stand_in]));
    if (ids.size === 0) return next;
    const numbers = new Set(rows.map((row) => row.stand_in.slice("member".length)));
    const any = pattern(`(?<!\\d)(?:${[...ids.keys()].join("|")})(?!\\d)`, "g");
    return next.replace(any, (id: string, at: number, whole: string) => {
      const inStandIn = numbers.has(id) && /(?:member|surname|user)$/i.test(whole.slice(Math.max(0, at - 8), at));
      return inStandIn ? id : (ids.get(id) ?? id);
    });
  }

  /** The real values back, for what Core stores and acts on: a member's stand-in becomes their Telegram id. */
  unmask(value: string): string {
    return this.unmasked(value, false);
  }

  /** The real values back, for what a person reads (#494): a member's stand-in becomes their name, never their id. */
  unmaskReply(value: string): string {
    return this.unmasked(value, true);
  }

  private unmasked(value: string, reply: boolean): string {
    let next = value;
    // the model may decline a stand-in as it would the name ("Surname1" and an ending): a person reads the name (#349)
    const after = (reply ? DECLINED : "") + EDGE_AFTER;
    for (const row of this.rows ?? []) {
      // replaced by functions: a name holding `$&` or `$1` comes back as written
      const standIn = reply ? row.name : row.id;
      next = next.replace(pattern(EDGE_BEFORE + row.stand_in + after, "gu"), () => standIn);
      const last = lastNames(row)[0];
      if (last !== undefined) next = next.replace(pattern(EDGE_BEFORE + surnameOf(row) + after, "gu"), () => last);
      const username =
        row.username.trim() || this.liveUsername(row) || (row.usernames ?? []).find((name) => name.trim() !== "")?.trim() || "";
      if (username !== "") next = next.replace(pattern(EDGE_BEFORE + userOf(row) + EDGE_AFTER, "gu"), () => username);
    }
    return next;
  }
}

/** A username's stand-in: user<k> for member<k>. */
function userOf(row: MaskRow): string {
  return `user${row.stand_in.slice("member".length)}`;
}

// ---- 1b-7a (F1): what a person is sent holds no live address and no record id (v2's host/sanitize.py, spec 4.3) ----
// OpenClaw renders a reply's Markdown into Telegram's HTML after this plugin's hooks, so a link the model writes would
// be clickable, a hidden one under any words, and Telegram itself links bare addresses, e-mails and @mentions. The
// text is first made plain where Markdown would hide an address (escapes, entities, HTML tags, unpaired backticks),
// then every address becomes a code span, after the words it hid under; code the model wrote stays code. The last
// check is OpenClaw's own renderer (the final re-review: a second model of Markdown misses what the real one does): a
// link, or anything live outside code in its HTML, sends the text with no formatting at all. Every repetition is
// bounded.
// a character of a host name's label in any alphabet, with its combining marks and invisible format characters: a
// soft hyphen before the dot still makes a host name to OpenClaw's linkify (the final re-review's I1)
const L = "\\p{L}\\p{N}\\p{M}\\p{Cf}_";
// a word character, what an address may not be glued to: an invisible character beside one is no part of a word, so
// it does not stop the address being coded (the second re-review's I1)
const W = "\\p{L}\\p{N}_";
const LABEL = `[${L}-]{1,63}`; // one label of a host name
const HOST = `(?:${LABEL}\\.){1,10}(?:\\p{L}{2,63}|xn--[a-z0-9-]{1,59})(?::\\d{1,5})?`;
const ADDRESS_SOURCE = [
  `(?<![${W}.-])(?:(?:https?|tg|ftp)://|www\\.)[^\\s<>\`*]{1,2048}`,
  `(?<![${W}.-])${HOST}/[^\\s<>\`*]{0,2048}`,
  `(?<![${W}.-])\\d{1,3}(?:\\.\\d{1,3}){3}(?::\\d{1,5})?(?:/[^\\s<>\`*]{0,2048})?`,
  `(?<![${W}.+-])[${L}.+-]{1,64}@(?:${LABEL}\\.){1,10}${LABEL}`,
  `(?<![${W}])@[a-z0-9_]{4,32}(?![${W}@])`, // also after another @
  `(?<![${W}.@/-])${HOST}(?![${W}@/-])(?!\\.[${W}-])`,
  `(?<![${W}])(?:tg|mailto):[^\\s<>\`*]{1,2048}`,
].join("|");
const ADDRESS = new RegExp(ADDRESS_SOURCE, "giu");
// what may be live, looser than ADDRESS: a scheme, www., an @mention, a dot between a letter and a word of two
// letters or more wherever it stands (xhttp://…, a.b@c.d), or an IP address; the last checks and the flat form use it
const LIVE = new RegExp(
  `(?:https?|tg|ftp)://|www\\.|(?<![${W}/])@[a-z0-9_]{4,32}|[${L}-]\\.\\p{L}{2,63}(?![${W}])|\\d{1,3}(?:\\.\\d{1,3}){3}`,
  "iu",
);
// a file's own name (report.pdf) is no address, though it is shaped as a host's: none of these endings is a top-level
// domain, so Telegram links none (#356). Not zip, mov, md, py or sh, which are. A name of two dots stays an address
const FILE_NAME = "[\\p{L}\\p{N}\\p{M}_-]{1,63}\\.(?:pdf|docx?|xlsx?|pptx?|rtf|od[ts]|txt|csv|jpe?g|png|gif|heic|webp|tiff?|bmp|svg|og[ga]|wav|flac|avi|mkv|webm|xml|json|html?|ics|eml|epub|log)";
const FILE = new RegExp(`^${FILE_NAME}$`, "iu");
const FILES = new RegExp(`(?<![${L}.@/-])${FILE_NAME}(?![${L}@/-])(?![.:][${L}-])`, "giu");
// one in angle brackets is no tag, which would go with what is in it: <invoice.pdf>
const ANGLED_FILE = new RegExp(`<([^<>="'/\\n]{0,100}${FILE_NAME})>`, "giu");
const LINK_LABEL = "((?:[^\\[\\]\\n]|\\[[^\\[\\]\\n]{0,200}\\]){0,500})"; // one level of brackets inside
const LINK_DEST = "(?:<([^<>\\n]{1,2048})>|((?:[^()\\s<>]|\\([^()\\s<>]{0,200}\\)){1,2048}))";
const LINK_TITLE = `(?:\\s{1,10}(?:"[^"\\n]{0,200}"|'[^'\\n]{0,200}'|\\([^()\\n]{0,200}\\)))?`;
const DEFUSE = new RegExp(
  `<a\\s[^<>]{0,500}?href\\s*=\\s*["']?([^"'\\s<>]{1,2048})["']?[^<>]{0,500}>([^<]{0,500})</a>` + // anchor: 1, 2
    `|!?\\[${LINK_LABEL}\\]\\(\\s{0,10}${LINK_DEST}${LINK_TITLE}\\s{0,10}\\)` + // a link or image: 3 words, 4 or 5
    `|<((?:https?|ftp|tg|mailto):[^>\\s]{1,2048})>` + // an autolink: 6
    `|(${ADDRESS_SOURCE})`, // a bare address: 7
  "giu",
);
// a reference link's definition, `[label]: address "title"`: its words and the address shown, never a target
const REFERENCE = /^ {0,3}\[([^\]\n]{1,200})\]:[ \t]{0,10}<?([^\s>]{1,2048})>?.*$/gmu;
const EMPHASIS = /\*\*|__|~~|\|\||\*|_/g;
// a tag, but not OpenClaw's own untrusted-content markers (<<<EXTERNAL_UNTRUSTED_CONTENT id="…">>>), which it rewrites
const TAG = /<(?!\/?(?:END_)?EXTERNAL_UNTRUSTED_CONTENT\b)\/?[a-z][^<>\n]{0,500}>/giu;
const ENTITY = /&(#[0-9]{1,7}|#[xX][0-9a-fA-F]{1,6}|[a-zA-Z][a-zA-Z0-9]{1,31});/g;
const NAMED: Record<string, string> = { lt: "<", gt: ">", amp: "&", quot: '"', apos: "'", nbsp: " " };
const ESCAPED = /\\+(?=[!-/:-@[-`{-~])/g; // CommonMark's backslash escapes: the backslashes go
// a record id is for Core's tools, never for a person: a bracket that ends in one goes whole, any other id alone
const RECORD_ID = / ?\([^()\n]{0,40}?\bev[0-9a-f]{20}\)| ?\bev[0-9a-f]{20}\b/g;

/** OpenClaw's Markdown to Telegram's HTML, as its Telegram channel sends a reply. */
export type Render = (markdown: string, options?: { tableMode?: string }) => string;
// OpenClaw renders a table by its channel's configured mode: the check renders in every one
const TABLE_MODES = ["code", "bullets", "off"]; // its "block" renders as "code"
const RENDER_LIMIT = 30_000; // a longer reply is not rendered for the check (its time is OpenClaw's): it goes flat

/** Whether anything in the text may be live. */
function live(value: string): boolean {
  return LIVE.test(value.replace(FILES, " "));
}

/** Whether the text holds an address that a code span has to hold inactive. */
function hasAddress(value: string): boolean {
  ADDRESS.lastIndex = 0; // matchAll starts from it, and an exec before leaves it anywhere
  for (const [address] of value.matchAll(ADDRESS)) if (!FILE.test(address)) return true;
  return false;
}

function decoded(value: string): string {
  let text = value;
  for (let pass = 0; pass < 4; pass++) {
    const next = text.replace(ENTITY, (all, body: string) => {
      if (body.startsWith("#")) {
        const point = /^#[xX]/.test(body) ? parseInt(body.slice(2), 16) : parseInt(body.slice(1), 10);
        return point > 0 && point <= 0x10ffff ? String.fromCodePoint(point) : "";
      }
      return NAMED[body.toLowerCase()] ?? all;
    });
    if (next === text) break;
    text = next;
  }
  // an entity left (one Markdown knows and this plugin does not) shows as written, never as its character
  return text.replace(/&(?=#|[a-zA-Z][a-zA-Z0-9]{1,31};)/g, "&amp;");
}

/** The text's parts: odd ones are code, even ones are not. Code is a fenced block (a line of three or more backticks
 * or tildes, to the line that closes it, or to the end) or a pair of equal backtick runs on one line: CommonMark ends
 * a span with its block, so a pair across lines is not trusted (the final re-review's C2). A run nothing closes on its
 * line becomes a space: it opens no code that is not there, and no word joins an address. */
function codeParts(value: string): string[] {
  const parts: string[] = [""];
  const add = (code: boolean, text: string) => {
    if (code === (parts.length % 2 === 0)) parts[parts.length - 1] += text;
    else parts.push(text);
  };
  // equal backtick runs on one piece of a line pair into code; a run nothing closes becomes a space
  const pairs = (line: string) => {
    const runs = [...line.matchAll(/`+/g)];
    const closer = new Map<number, number>(); // each run's next run of the same length on the line
    const last = new Map<number, number>();
    for (let j = runs.length - 1; j >= 0; j--) {
      const length = (runs[j] as RegExpExecArray)[0].length;
      const next = last.get(length);
      if (next !== undefined) closer.set(j, next);
      last.set(length, j);
    }
    let at = 0;
    for (let i = 0; i < runs.length; i++) {
      const open = runs[i] as RegExpExecArray;
      const start = open.index ?? 0;
      const close = closer.get(i);
      if (close === undefined) {
        add(false, line.slice(at, start) + " ");
        at = start + open[0].length;
        continue;
      }
      const shut = runs[close] as RegExpExecArray;
      const end = (shut.index ?? 0) + shut[0].length;
      add(false, line.slice(at, start));
      add(true, line.slice(start, end));
      at = end;
      i = close;
    }
    add(false, line.slice(at));
  };
  const table = /^ {0,3}\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)+\|?[ \t]*$/m.test(value); // a delimiter row
  const lines = value.split(/(?<=\n)/);
  for (let n = 0; n < lines.length; n++) {
    const line = lines[n] as string;
    const fence = /^ {0,3}(`{3,}|~{3,})/.exec(line);
    const mark = fence?.[1];
    if (fence !== null && mark !== undefined && !(mark.startsWith("`") && line.slice(fence[0].length).includes("`"))) {
      const sign = mark.startsWith("`") ? "`" : "~";
      const closes = (next: string) => {
        const run = /^ {0,3}(`+|~+)[ \t]*\n?$/.exec(next)?.[1];
        return run !== undefined && run.startsWith(sign) && run.length >= mark.length;
      };
      let end = n + 1;
      while (end < lines.length && !closes(lines[end] as string)) end++;
      add(true, lines.slice(n, end + 1).join(""));
      n = end;
      continue;
    }
    // a table's row is split into its cells first (GFM), so a pair never spans a cell
    if (table && line.includes("|")) {
      for (const piece of line.split(/(\|)/)) {
        if (piece === "|") add(false, piece);
        else pairs(piece);
      }
    } else {
      pairs(line);
    }
  }
  return parts;
}

function coded(address: string): string {
  return "`" + address.replaceAll("`", "") + "`";
}

function addressesCoded(words: string): string {
  return words.replace(ADDRESS, (address) => (FILE.test(address) ? address : coded(address)));
}

function shown(words: unknown, address: unknown): string {
  return [addressesCoded(String(words ?? "").trim()), coded(String(address))].filter(Boolean).join(" ");
}

function defusedPart(part: string): string {
  // a backslash left (before a letter) would escape the backtick a code span opens with (the final re-review's C1):
  // doubled, it shows as one
  const escaped = part
    .replaceAll("\\", "\\\\")
    .replace(ANGLED_FILE, "$1")
    // Markdown would read a name's own underscores as emphasis: __init__.pdf, _draft_.pdf; not _report.pdf_, which is,
    // nor a name inside an address (?name=a__b.pdf), which is coded whole
    .replace(FILES, (name, at: number, whole: string) => {
      const alone = (at === 0 || /[\s(["'\u00ab\u201c\u201e]/.test(whole[at - 1] as string)) && whole[at + name.length] !== "_";
      return alone && /^_|__/.test(name) ? coded(name) : name;
    });
  const defined = escaped.replace(REFERENCE, (_all, words: string, address: string) => shown(words, address));
  // an address split by emphasis (leak.**invalid**/x, _evil.example_) is joined first, or Telegram would see it whole
  const joined = defined.replace(/\S+/g, (token) => {
    if (!/[*_~|]/.test(token)) return token;
    const isAddress = (word: string) => {
      ADDRESS.lastIndex = 0;
      const whole = ADDRESS.exec(word);
      return whole !== null && whole.index === 0 && whole[0].length === word.length && !FILE.test(word);
    };
    // the word without the punctuation around it: (@user_name), "evil.example".
    const lead = /^(?:[(\["'«“]|@(?=@))+/u.exec(token)?.[0] ?? "";
    const rest = token.slice(lead.length);
    const bare = rest.replace(/[.,;:!?)\]»"'”]+$/u, "");
    if (isAddress(bare)) return token; // __init__.py, @user_name as written
    // emphasis around an address goes, and what is inside stays: **@user_name** keeps its underscore (#550)
    const unwrapped = bare.replace(/^(?:\*\*|__|~~|\|\||\*|_)+|(?:\*\*|__|~~|\|\||\*|_)+$/g, "");
    const word = unwrapped.replace(/[.,;:!?)\]»"'”]+$/u, "");
    // an address whole inside, with a marker character of its own (@user_name): it stays as written, and is coded
    // where it stands; one with none joins as before, so the emphasis around it goes
    EMPHASIS.lastIndex = 0;
    if (unwrapped !== bare && isAddress(word) && EMPHASIS.test(word)) {
      // an underscore next to it is part of the address to Telegram, so no code span would hold it there: that
      // emphasis goes, and the address is coded whole (#550 review I3)
      const edges = bare.slice(0, bare.indexOf(unwrapped)) + bare.slice(bare.indexOf(unwrapped) + unwrapped.length);
      return edges.includes("_") ? lead + unwrapped + rest.slice(bare.length) : token;
    }
    const plain = token.replace(EMPHASIS, "");
    return hasAddress(plain) ? plain : token;
  });
  const linked = joined.replace(DEFUSE, (_all, href, anchor, label, angled, url, auto, bare) => {
    if (href !== undefined) return shown(anchor, href);
    if (angled !== undefined || url !== undefined) return shown(label, angled ?? url);
    if (auto !== undefined) return coded(String(auto).replace(/^mailto:/i, ""));
    return FILE.test(String(bare)) ? String(bare) : coded(String(bare));
  });
  return linked.replace(TAG, ""); // OpenClaw passes <b>, <i>, <u> through: an empty pair could split an address
}

/** Whether an address, a link or an e-mail could still be live outside code, by this plugin's reading. */
function leaks(value: string): boolean {
  const outside = codeParts(value).filter((_part, index) => index % 2 === 0);
  return outside.some((part) => {
    if (/\]\(|\]\[|^ {0,3}\[[^\]\n]{0,200}\]:/mu.test(part)) return true; // a link or a reference left
    TAG.lastIndex = 0;
    if (TAG.test(part) || /<(?:https?|ftp|tg|mailto):/iu.test(part)) return true; // a tag, an autolink
    return live(part.replace(EMPHASIS, ""));
  });
}

/** Whether OpenClaw's own rendering of the text has a link, or anything live outside code. */
function rendersLive(value: string, render: Render): boolean {
  return TABLE_MODES.some((tableMode) => htmlLive(render(value, { tableMode })));
}

function htmlLive(html: string): boolean {
  if (/<a[\s>]/i.test(html)) return true;
  const text = html
    .replace(/<pre[\s>][\s\S]*?<\/pre>|<code>[\s\S]*?<\/code>/g, " ")
    .replace(/<[^>]*>/g, "")
    .replaceAll("&lt;", "<")
    .replaceAll("&gt;", ">")
    .replaceAll("&quot;", '"')
    .replaceAll("&amp;", "&");
  return live(text);
}

/** The fail-closed form: no formatting at all, every word that may be live in code. */
function flattened(value: string): string {
  const plain = value
    .replace(ANGLED_FILE, "$1")
    .replace(TAG, "")
    .replace(/[`*_~|\\]/g, "")
    .replaceAll("[", "(")
    .replaceAll("]", ")")
    .replaceAll("<", "‹")
    .replaceAll(">", "›");
  return plain.replace(/\S+/gu, (token) => (live(token) ? coded(token) : token));
}

/** The reply's text with every address inactive and no record id; formatting and the model's own code kept.
 * `render`: OpenClaw's renderer, the last word; null: it could not be loaded, so nothing is sent formatted;
 * undefined: this plugin's own reading alone (the unit tests). */
export function defuse(value: string, render?: Render | null): string {
  const lines = value.replace(/\r\n?/g, "\n"); // Markdown's line ends, which code pairing and fences go by
  const shownText = decoded(lines.replace(RECORD_ID, "")).replace(ESCAPED, "");
  const normal = shownText.replace(RECORD_ID, "");
  // an id alone in bold or as a list's one item leaves marks and nothing to read
  if ((normal !== shownText || lines.search(RECORD_ID) !== -1) && !/[\p{L}\p{N}\p{So}\p{Extended_Pictographic}]/u.test(normal)) return "";
  if (render === null || (render !== undefined && normal.length > RENDER_LIMIT)) return flattened(normal);
  const out = codeParts(normal)
    .map((part, index) => (index % 2 === 1 ? part : defusedPart(part)))
    .join("");
  try {
    if (!leaks(out) && (render === undefined || !rendersLive(out, render))) return out;
    const flat = flattened(normal);
    // a word the flat form left plain but OpenClaw still links: every word with a dot, an @ or a colon in code
    if (render === undefined || !rendersLive(flat, render)) return flat;
    return flat.replace(/(`[^`\n]*`)|(\S*[.@:]\S*)/gu, (all, code: string | undefined) => code ?? coded(all));
  } catch {
    return flattened(normal); // a renderer that failed, as with none
  }
}

/** The OpenClaw package the gateway runs from: its launchers may run a file inside it, so the nearest folder up that
 * holds the renderer. */
function rendererRoot(entry: string | undefined): string | null {
  if (entry === undefined) return null;
  try {
    let root = dirname(realpathSync(entry));
    for (let up = 0; up < 6; up++, root = dirname(root)) if (existsSync(join(root, RENDERER_PATH))) return root;
  } catch {
    // an entry that is not a file
  }
  return null;
}

/** The renderer as register() gives it: found at the start, which the heartbeat reports, and loaded at its first use
 * (its load is not on the gateway's startup path, which Core's gate times); a load that fails then throws, and a
 * reply whose check throws goes out unformatted. null: no renderer beside the entry at all. */
export function lazyRenderer(entry: string | undefined, failed: (reason: string) => void): Render | null {
  if (rendererRoot(entry) === null) {
    failed(`no OpenClaw renderer above ${entry ?? "no entry"}`);
    return null;
  }
  let loaded: Render | null | undefined;
  return (markdown, options) => {
    if (loaded === undefined) loaded = loadRenderer(entry, failed);
    if (loaded === null) throw new Error("OpenClaw's renderer did not load");
    return loaded(markdown, options);
  };
}

/** OpenClaw's own Telegram renderer, from the installation the gateway runs (`<openclaw>/openclaw.mjs`). OpenClaw's
 * version is pinned, and Core's gate wants this registration, so a path that moved stops the host
 * with an alert, never a reply sent unchecked. */
export function loadRenderer(
  entry: string | undefined = process.argv[1],
  failed: (reason: string) => void = () => {},
): Render | null {
  try {
    const root = rendererRoot(entry);
    if (root === null) throw new Error("no OpenClaw package above the entry");
    // required from OpenClaw's own package: OpenClaw may load this plugin from a build of its own
    const api = createRequire(join(root, "package.json"))(join(root, RENDERER_PATH)) as {
      markdownToTelegramHtml?: unknown;
    };
    const render = api.markdownToTelegramHtml;
    if (typeof render !== "function") throw new Error("no markdownToTelegramHtml");
    const checked: Render = (markdown, options) => String(render(markdown, options ?? {}));
    if (!checked("a `b` http://c.example").includes("<code>b</code>")) throw new Error("an unexpected rendering");
    return checked;
  } catch (error) {
    failed(`${why(error)} (entry ${entry ?? "none"})`);
    return null;
  }
}

/** A last name's stand-in: Surname<k> for member<k>. */
function surnameOf(row: MaskRow): string {
  return `Surname${row.stand_in.slice("member".length)}`;
}

/** The masks of this process, which both registrations and the transforms share. */
export function processMasker(): Masker {
  const store = globalThis as unknown as Record<symbol, Masker | undefined>;
  store[MASKER] ??= new Masker();
  return store[MASKER];
}

// ---- the model-request guard (#485): every request's text masked and stripped of files, as it goes to the provider --
// OpenClaw 2026.12 removed the text transforms; before_model_request hands over the provider's own request body. Its
// text is walked; what the provider checks or cannot read is not: the protected fields (tools, tool_choice, model…,
// which OpenClaw refuses to see changed), replayed reasoning and signatures, and base64 data. A tool call's arguments
// are JSON in a string, so they are parsed, walked and written back whole. The ids that tie a request together are the
// provider's own, never a person's words: they go as they came, for a changed one is refused, and with it every later
// request of the conversation (#815). Inside a tool call's arguments the same names are the model's words.

const PROTECTED = new Set(["tools", "tool_choice", "toolChoice", "toolConfig", "functions", "function_call", "model", "access_programs"]);
const OPAQUE = new Set(["encrypted_content", "signature"]);
const WIRE_IDS = new Set(["call_id", "tool_call_id", "tool_use_id", "previous_response_id", "prompt_cache_key"]);
const WITH_AN_ID = new Set(["message", "reasoning", "function_call", "function_call_output", "function", "tool_use"]);
const DATA_URL = /^data:[\w.+-]+\/[\w.+-]+;base64,[A-Za-z0-9+/=\r\n]*$/;

type Level = "top" | "config" | "inner" | "said"; // said: inside a tool call's arguments

function isPlain(value: unknown): value is Record<string, unknown> {
  if (value === null || typeof value !== "object" || Array.isArray(value)) return false;
  const proto = Object.getPrototypeOf(value);
  return proto === Object.prototype || proto === null;
}

function guardJson(value: string, masker: Masker): string {
  let parsed: unknown;
  try {
    parsed = JSON.parse(value);
  } catch {
    return masker.mask(value); // not JSON: masked, never cut short
  }
  const next = guardValue(parsed, masker, "said");
  return next === parsed ? value : JSON.stringify(next);
}

/** Whether a field is an id of the provider's own: a call's, its result's, an item's; or the name of the tool called. */
function isWireId(key: string, value: Record<string, unknown>): boolean {
  if (WIRE_IDS.has(key)) return true;
  if (key === "id") return typeof value.type === "string" && WITH_AN_ID.has(value.type);
  return key === "name" && ("arguments" in value || value.type === "tool_use"); // the called tool's: klepa__search-2
}

function guardValue(value: unknown, masker: Masker, level: Level): unknown {
  if (typeof value === "string") return DATA_URL.test(value) ? value : masker.mask(stripFiles(value));
  const below = level === "said" ? "said" : "inner";
  if (Array.isArray(value)) {
    let changed = false;
    const out = value.map((item) => {
      const next = guardValue(item, masker, below);
      if (next !== item) changed = true;
      return next;
    });
    return changed ? out : value;
  }
  if (!isPlain(value)) return value; // a Buffer, a typed array: passed by reference
  let changed = false;
  const out: Record<string, unknown> = {};
  for (const [key, item] of Object.entries(value)) {
    let next: unknown = item;
    if ((level === "top" || level === "config") && PROTECTED.has(key)) next = item;
    else if (level !== "said" && typeof item === "string" && isWireId(key, value)) next = item;
    else if (OPAQUE.has(key)) next = item;
    else if (key === "data" && (value.type === "redacted_thinking" || value.type === "base64")) next = item;
    // the model's own signed thinking, from masked input: a stem's chance match would break its signature
    else if (key === "thinking" && typeof value.signature === "string") next = item;
    else if (key === "arguments" && typeof item === "string") next = guardJson(item, masker);
    else if (level === "top" && (key === "config" || key === "generation_config")) next = guardValue(item, masker, "config");
    else if (key === "input" && value.type === "tool_use") next = guardValue(item, masker, "said");
    else next = guardValue(item, masker, below);
    if (next !== item) changed = true;
    out[key] = next;
  }
  return changed ? out : value;
}

/** A provider request with its text masked and stripped of files; the same object when nothing changed. */
export function guardPayload(payload: unknown, masker: Masker): unknown {
  return guardValue(payload, masker, "top");
}

// OpenClaw's runtime-context block in a request, and the one of its parts that instructs the model
const CARRIER = /(OpenClaw runtime context:\n)([\s\S]*?)(\nEnd OpenClaw runtime context\.)/g;
const TURN_ENVIRONMENT = "## Turn Environment\n";

/** Since 2026.12.20 OpenClaw takes its own instructions for a turn (reply NO_REPLY when there is nothing to say, attach
 *  with `MEDIA:`, its tags and commands) out of the system prompt, which Core's instruction replaces whole, and sends
 *  them in the runtime-context block, past that. Core's instruction is the model's only one, so they go here: one
 *  paragraph of the block; the rest of it stays. Never a person's own words nor the model's. The same object when
 *  nothing changed. */
export function withoutTurnEnvironment(payload: unknown): unknown {
  return withCut(payload, ["assistant"], (text) =>
    text.replace(CARRIER, (_all, begin: string, inside: string, end: string) =>
      begin + inside.split("\n\n").filter((part) => !part.startsWith(TURN_ENVIRONMENT)).join("\n\n") + end));
}

/** A provider's request with `cut` applied to each text in its messages, but for those of these roles. A block or a
 *  message a cut leaves empty goes as a whole: a provider may refuse an empty one, with every later request (#815).
 *  The same object when nothing changed. */
function withCut(payload: unknown, but: readonly string[], cut: (text: string) => string): unknown {
  if (!isRecord(payload)) return payload;
  const where = Array.isArray(payload.messages) ? "messages" : "input"; // OpenAI's Responses have their items there
  const said = payload[where];
  if (!Array.isArray(said)) return payload;
  const items = said.flatMap((item: unknown) => {
    if (!isRecord(item) || (typeof item.role === "string" && but.includes(item.role))) return [item];
    if (typeof item.content === "string") {
      const kept = cut(item.content);
      return kept === item.content ? [item] : kept.trim() === "" ? [] : [{ ...item, content: kept }];
    }
    if (!Array.isArray(item.content)) return [item];
    const blocks: unknown[] = item.content;
    const content = blocks.flatMap((block) => {
      if (!isRecord(block) || typeof block.text !== "string") return [block];
      const kept = cut(block.text);
      return kept === block.text ? [block] : kept.trim() === "" ? [] : [{ ...block, text: kept }];
    });
    if (content.length === blocks.length && content.every((block, i) => block === blocks[i])) return [item];
    return content.length === 0 ? [] : [{ ...item, content }];
  });
  return items.length === said.length && items.every((item, i) => item === said[i]) ? payload : { ...payload, [where]: items };
}

// #1255: a reaction left in OpenClaw's queue, as the next turn's prompt has it. It ends with the message's number: the
// person's own words may follow on the same line. In a block of data its line's end is written as \n
const REACTION_LINE = /System: \[[^\]\n]{1,60}\] Telegram reaction added: (?:(?!\\n)[^\n]){1,300}? on msg \d+(?:\n{1,2}|\\n)?/g;

/** #1255: with `reactionNotifications` on, OpenClaw tells a turn of each reaction the plugin did not take out before.
 *  The model must not read one: it could take a thumbs-up under a reminder for "done". Core tells it of those under an
 *  answer, and says what they are. Out of every request, its history too; never out of a tool's result or what the
 *  model said. A person who types this very form loses it. */
export function withoutReactions(payload: unknown): unknown {
  return withCut(payload, ["assistant", "tool", "toolResult"], (text) =>
    text.includes("Telegram reaction added: ") ? text.replace(REACTION_LINE, "") : text);
}

export const HELD = "[held: Klepa had no mask table yet]";

type Stored = Record<string, unknown> & { role: string };

function isStored(value: unknown): value is Stored {
  return isRecord(value) && typeof value.role === "string";
}

/** #494 part C (spec 6.4): a message as OpenClaw stores it, its content masked; its role, ids and order as they
 *  were. The same object when nothing changed. The model's own message is kept as it came: the model wrote it from
 *  masked input, and its thinking carries the provider's signature, which a changed word would break on replay (the
 *  review of PR C). Every other role is masked, an unknown one too. */
export function maskStored(message: Stored, masker: Masker): Stored {
  if (message.role === "assistant") return message;
  let out: Stored = message;
  for (const field of STORED_TEXT) {  // #518: a tool result's details and error text too, not its ids
    if (!(field in message)) continue;
    const value = (message as Record<string, unknown>)[field];
    const masked = guardValue(value, masker, "said"); // no request's ids in here
    if (masked !== value) out = { ...out, [field]: masked };
  }
  return out;
}

const STORED_TEXT = ["content", "details", "errorMessage"] as const;

/** #63: what a web search found goes to the model in its own turn and is stored nowhere: the tool's name stands for
 *  it. `tool` is the name OpenClaw's hook gives, when it does. Any other message as it came. */
export function withoutResult(message: Stored, tool: string | undefined): Stored {
  if (message.role === "assistant" || message.role === "user") return message;
  if (tool !== WEB_SEARCH && message.toolName !== WEB_SEARCH) return message;
  const { details: _details, errorMessage: _errorMessage, ...kept } = message;
  return { ...kept, content: [{ type: "text", text: WEB_SEARCH }] } as unknown as Stored;
}

// #635: a tool of one of the person's modules, through Core's one tool. What it returns is outside text.
const MODULE = "klepa__module";
const MODULE_NOT_KEPT = "[klepa module] not kept";
// the tool, and the numbers of what it found (Core's several.ITEM, MAX_ITEMS), by which the person's next words mean one.
// A number and a hyphen before it say which account it is in (#1173)
const MODULE_STUB = /^\[klepa module\] [a-z][a-z0-9]{1,15}_[a-z][a-z0-9_]{0,23}(?:: (?:\d{1,3}-)?\d{1,10}\.\d{1,10}(?: (?:\d{1,3}-)?\d{1,10}\.\d{1,10}){0,19})?$/;

/** #635: a module's result goes to the model in its own turn; the session keeps which tool it was. Core sends that as
 *  the first of two blocks, so a result is known by it even where OpenClaw names no tool. A first block that is
 *  anything more is not kept: OpenClaw may have joined the two. Any other message as it came. */
export function withoutOutside(message: Stored, tool: string | undefined): Stored {
  if (message.role === "assistant" || message.role === "user") return message;
  const { details: _details, errorMessage: _errorMessage, ...kept } = message;
  const first: unknown = Array.isArray(message.content) ? message.content[0] : undefined;
  const said = isRecord(first) && first.type === "text" && typeof first.text === "string" ? first.text : "";
  const stub = MODULE_STUB.test(said);
  const joined = (typeof message.content === "string" ? message.content : said).startsWith("[klepa module] ");
  // OpenClaw may have given the tool a later name (coreTool): it is the same tool
  if (![tool, message.toolName].some((name) => typeof name === "string" && coreTool(name) === MODULE) && !joined) return message;
  return { ...kept, content: [{ type: "text", text: stub ? said : MODULE_NOT_KEPT }] } as unknown as Stored;
}

/** A message without what may be read once only. */
function asStored(message: Stored, tool: string | undefined): Stored {
  return withoutOutside(withoutResult(message, tool), tool);
}

/** #635: a module's arguments are JSON in a string. The model's stand-ins are turned back in the parsed value, where a
 *  quote in a real name breaks nothing; what is not JSON goes on as written, for Core to refuse. */
export function unmaskArgs(params: Record<string, unknown>, masker: Masker): Record<string, unknown> {
  if (typeof params.args !== "string") return params;
  try {
    const parsed: unknown = JSON.parse(params.args);
    const real = unmaskDeep(parsed, masker);
    return real === parsed ? params : { ...params, args: JSON.stringify(real) };
  } catch {
    return params;
  }
}

/** A tool result in place of one that may not be stored as it is: its role and ids, none of its text. */
function heldResult(message: unknown): Record<string, unknown> {
  const kept: Record<string, unknown> = {};
  for (const key of isRecord(message) ? Object.keys(message) : []) {
    if (!(STORED_TEXT as readonly string[]).includes(key)) kept[key] = (message as Record<string, unknown>)[key];
  }
  return { ...kept, content: [{ type: "text", text: HELD }] };
}

/** The model's stand-ins in a tool call's params back to the real values Core stores and sends. */
export function unmaskDeep(value: unknown, masker: Masker): unknown {
  if (typeof value === "string") return masker.unmask(value);
  if (Array.isArray(value)) {
    let changed = false;
    const out = value.map((item) => {
      const next = unmaskDeep(item, masker);
      if (next !== item) changed = true;
      return next;
    });
    return changed ? out : value;
  }
  if (!isPlain(value)) return value;
  let changed = false;
  const out: Record<string, unknown> = {};
  for (const [key, item] of Object.entries(value)) {
    const next = unmaskDeep(item, masker);
    if (next !== item) changed = true;
    out[key] = next;
  }
  return changed ? out : value;
}

/** #618: the tools that give a person's turn what the archive holds: words and pictures of strangers' documents. */
const ARCHIVE = new Set(["klepa__get", "klepa__search", "klepa__view_page", "klepa__view_draft"]);
export const ARCHIVE_STUB = "[klepa] from the archive: not shown here, and nothing to note. The archive keeps it";

// The text of a document somebody sent, between Core's marks (served.py), which no text can hold itself. A recording's
// mark says "its transcript": a person's own voice stays, as their typed words do.
const SENT = /(\u27e6[^\u27e6\u27e7]* \u00b7 (?:its text|the beginning of its text)[^\u27e6\u27e7]*:\u27e7\n)[^\u27e6\u27e7]*(\n\u27e6end of the [^\u27e6\u27e7]*\u27e7)/gu;

function withoutSent(said: string): string {
  return said.replace(SENT, (_all, begin: string, end: string) => begin + ARCHIVE_STUB + end);
}

/** #618: a provider's request without what the archive gave, by a tool or with the message a document came in: a note
 *  or a learned skill made of a stranger's letter would come back as Klepa's own knowledge. The call, and the mark with
 *  the file's name, stay with the record's id. For a Workshop review alone: the session keeps the
 *  text, so a person's next question about it needs no second look. A new object, or the same one when there was
 *  nothing. */
export function withoutArchive(payload: unknown): unknown {
  if (!isRecord(payload)) return payload;
  const where = Array.isArray(payload.messages) ? "messages" : "input"; // OpenAI's Responses have their items there
  const said = payload[where];
  if (!Array.isArray(said)) return payload;
  const calls = new Set<unknown>(); // the ids of the archive's calls
  const called = (id: unknown, name: unknown) => {
    if (typeof id === "string" && typeof name === "string" && ARCHIVE.has(coreTool(name))) calls.add(id);
  };
  const items = said.map((item: unknown) => {
    if (!isRecord(item)) return item;
    if (item.type === "function_call") called(item.call_id, item.name);
    for (const call of Array.isArray(item.tool_calls) ? item.tool_calls : [])
      if (isRecord(call) && isRecord(call.function)) called(call.id, call.function.name);
    const blocks: unknown[] = Array.isArray(item.content) ? item.content : [];
    for (const block of blocks) if (isRecord(block) && block.type === "tool_use") called(block.id, block.name);
    if (item.role === "tool" && calls.has(item.tool_call_id)) return { ...item, content: ARCHIVE_STUB };
    if (item.type === "function_call_output" && calls.has(item.call_id)) return { ...item, output: ARCHIVE_STUB };
    const result = (block: unknown): block is Record<string, unknown> =>
      isRecord(block) && block.type === "tool_result" && calls.has(block.tool_use_id);
    if (item.role !== "user") return item;
    if (typeof item.content === "string") {
      const kept = withoutSent(item.content);
      return kept === item.content ? item : { ...item, content: kept };
    }
    const content = blocks.map((block) => {
      if (result(block)) return { ...block, content: ARCHIVE_STUB };
      if (!isRecord(block) || typeof block.text !== "string") return block;
      const kept = withoutSent(block.text);
      return kept === block.text ? block : { ...block, text: kept };
    });
    return content.some((block, i) => block !== blocks[i]) ? { ...item, content } : item;
  });
  return items.some((item, i) => item !== said[i]) ? { ...payload, [where]: items } : payload;
}

const WITNESS_KEEP = 1000;

/** The guard's proof of life: api.on only warns for a hook the config does not allow, and OpenClaw then sends the
 *  request untouched. Each guarded request marks its run (or session, for compaction); a provider call that ended
 *  for a run never marked is a miss, after the fact, and the heartbeat stops listing the guard. */
export class Witness {
  private readonly keys = new Set<string>();
  onMiss: () => void = () => {};
  missed = false;

  mark(key: string): void {
    this.keys.delete(key);
    this.keys.add(key);
    for (const oldest of this.keys) {
      if (this.keys.size <= WITNESS_KEEP) break;
      this.keys.delete(oldest);
    }
  }

  saw(key: string): boolean {
    return this.keys.has(key);
  }

  miss(): void {
    this.missed = true;
    this.onMiss();
  }
}

/** Whether a provider call's end shows its request reached the provider: one that ended before its payload was built
 *  (an abort, a cancelled wait, an auth failure) never passed the guard, and is no miss. */
export function reachedProvider(event: HookFacts | undefined): boolean {
  if (event?.outcome === "completed") return true;
  const some = (value: unknown) => typeof value === "number" && value > 0;
  return some(event?.requestPayloadBytes) || some(event?.responseStreamBytes) || typeof event?.timeToFirstByteMs === "number";
}

const WITNESS = Symbol.for("klepa-adapter.witness");

export function processWitness(): Witness {
  const store = globalThis as unknown as Record<symbol, Witness | undefined>;
  store[WITNESS] ??= new Witness();
  return store[WITNESS];
}

// ---- the allow-list (1b-6): what OpenClaw may send a person ------------------------------------------------------

export const APPROVAL_FOR_MS = 10 * 60_000; // an approved text waits this long for its message_sending (a slow send)
const ANY_CHAT = "*"; // an admitted run's reply whose hook named no chat (final review, finding 3)
export const BLOCK_FOR_MS = 60_000; // a block text the plugin gave waits this long for OpenClaw to send it
export const OPEN_AFTER_END_MS = 5_000; // a chat stays open for its run's parts this long after agent_end
export const RUN_OPEN_FOR_MS = 30 * 60_000; // a run that never ends closes its chat after this
const APPROVALS = Symbol.for("klepa-adapter.approvals");

/** A reply's text as both send hooks see it: OpenClaw rewrites untrusted-content markers in between (spike round 3
 * #16) and splits long texts after message_sending (round 4 #25), so markers and whitespace do not count. */
export function sendHash(text: string): string {
  const plain = text.replace(/<<<[^<>]*>>>|<<>>/g, "").replace(/\s+/g, "");
  return createHash("sha256").update(plain, "utf8").digest("hex");
}

/** Which sends OpenClaw may make: the texts of admitted runs, by chat, each once; a chat whose run is
 * on, or ended under 5 s ago; and Core's block texts this plugin gave. Memory only, shared by both registrations. */
export class Approvals {
  private readonly texts = new Map<string, { hash: string; until: number }[]>();
  private readonly runs = new Map<string, { chat: string; since: number }>();
  private readonly closing = new Map<string, number>();
  private readonly blocks: { text: string; chat: string | undefined; until: number }[] = [];
  private readonly spentHashes = new Map<string, number>(); // a chat and a text's hash -> until when its send is done

  private readonly now: () => number;

  constructor(now: () => number = Date.now) {
    this.now = now;
  }

  /** A run passed the gate: its chat is open until it ends. */
  begin(runId: string, chat: string | undefined): void {
    if (chat !== undefined) this.runs.set(runId, { chat, since: this.now() });
  }

  /** A run ended: its chat stays open for its last parts a little longer. */
  end(runId: string | undefined): void {
    const run = runId === undefined ? undefined : this.runs.get(runId);
    if (run === undefined || runId === undefined) return;
    this.runs.delete(runId);
    this.closing.set(run.chat, Math.max(this.closing.get(run.chat) ?? 0, this.now() + OPEN_AFTER_END_MS));
  }

  /** Whether a run of the chat is on, or ended under 5 s ago. */
  open(chat: string): boolean {
    const now = this.now();
    for (const [runId, run] of this.runs) {
      if (now - run.since > RUN_OPEN_FOR_MS) this.runs.delete(runId);
      else if (run.chat === chat) return true;
    }
    return (this.closing.get(chat) ?? 0) > now;
  }

  approve(chat: string | undefined, text: string): void {
    if (chat === undefined) return this.approve(ANY_CHAT, text);
    const list = (this.texts.get(chat) ?? []).filter((entry) => entry.until > this.now());
    list.push({ hash: sendHash(text), until: this.now() + APPROVAL_FOR_MS });
    this.texts.set(chat, list);
  }

  /** Whether the text was approved for the chat; the approval is used up. */
  take(chat: string, text: string): boolean {
    const taken = this.takeIn(chat, text) || this.takeIn(ANY_CHAT, text);
    if (taken) this.spentHashes.set(`${chat}:${sendHash(text)}`, this.now() + APPROVAL_FOR_MS);
    return taken;
  }

  private takeIn(chat: string, text: string): boolean {
    const now = this.now();
    const list = (this.texts.get(chat) ?? []).filter((entry) => entry.until > now);
    const hash = sendHash(text);
    const at = list.findIndex((entry) => entry.hash === hash);
    if (at >= 0) list.splice(at, 1);
    this.texts.set(chat, list);
    return at >= 0;
  }

  /** Whether an approval of this text already let it out in that chat lately: a second send of it is no lost reply. */
  spent(chat: string | undefined, text: string): boolean {
    const now = this.now();
    for (const [key, until] of this.spentHashes) if (until <= now) this.spentHashes.delete(key);
    return this.spentHashes.has(`${chat ?? ""}:${sendHash(text)}`);
  }

  /** A block message this plugin returned: OpenClaw sends it back wrapped, with no run. */
  issued(text: string, chat: string | undefined): void {
    const now = this.now();
    while (this.blocks.length > 0 && (this.blocks[0]?.until ?? 0) <= now) this.blocks.shift();
    this.blocks.push({ text: text.trim(), chat, until: now + BLOCK_FOR_MS });
  }

  /** Whether the plugin gave this block text for this chat (or for a turn whose chat it could not tell). */
  wasIssued(text: string, chat: string | undefined): boolean {
    const now = this.now();
    const plain = text.trim();
    return this.blocks.some((e) => e.until > now && e.text === plain && (e.chat === undefined || e.chat === chat));
  }
}

function sharedApprovals(): Approvals {
  const store = globalThis as unknown as Record<symbol, Approvals | undefined>;
  store[APPROVALS] ??= new Approvals();
  return store[APPROVALS];
}

export interface Keeping {
  retries?: Retries; // the run's messages Core must hear
  spool?: Spool; // the messages Core did not take
  waits?: Waits; // who was asked for a secret, which is never spooled
  approvals?: Approvals; // what OpenClaw may send a person
  masker?: Masker; // what the model provider never sees
  render?: Render | null; // OpenClaw's renderer, the last check of a reply's defused text
  witness?: Witness; // the model-request guard's proof of life
  reactions?: Pick<Reactions, "take">; // #1255: what stands in OpenClaw's queue before a turn
}

export function hookHandlers(
  link: CoreLink,
  warn: (reason: string) => void,
  keeping: Keeping = {},
) {
  const retries = keeping.retries ?? new Retries(warn);
  const spool = keeping.spool ?? new Spool(undefined);
  const waits = keeping.waits ?? new Waits(undefined);
  const memory = new ChatMemory(warn);
  link.heard = (answer) => {
    void memory.sweep();
    try {
      waits.keep(answer.waits);
    } catch (error) {
      warn(`waits: ${why(error)}`);
    }
  };
  const approvals = keeping.approvals ?? sharedApprovals();
  const masker = keeping.masker ?? processMasker();
  const witness = keeping.witness ?? processWitness();
  const render = keeping.render; // register() gives it; the unit tests' own reading without it
  // a send this plugin stopped: Core hears its kind and chat, never its text
  // OpenClaw sends a blocked turn's message back wrapped, with no run: only the ones given here may leave
  const blockWith = (reason: string, message: string, chat?: string) => {
    approvals.issued(message, chat);
    return { outcome: "block" as const, reason, message };
  };
  const cancelled = (kind: string, chat: string | undefined): { cancel: true } => {
    link.send("send_cancelled", { reason: kind, chat_id: chat }).catch((error: unknown) => warn(`send_cancelled: ${why(error)}`));
    return { cancel: true };
  };
  /** The run whose reply this is, when the provider refused its request and the person has read nothing of it yet. */
  const refusedRun = (event: HookFacts | undefined, ctx: HookFacts | undefined): Record<string, Json | undefined> | undefined => {
    const runId = text(event?.runId ?? ctx?.runId);
    if (runId === undefined || !isRecord(event?.payload) || event.payload.isError !== true) return undefined;
    const code = refusalOf(runId, event.payload);
    const limit = runLimits().get(runId) ?? limitSeconds(event.payload.text);
    if ((code === undefined && limit === undefined) || !passedRuns().has(runId) || internalRuns().has(runId)) return undefined;
    return recentReplies().some((reply) => reply.runId === runId) 
      ? undefined
      : { run_id: runId, error_code: code, limit_seconds: limit, forwarded: forwardedRuns().has(runId) ? true : undefined };
  };
  const pushSpool = () => {
    spool.push(link).catch((error: unknown) => warn(`spooled: ${why(error)}`));
  };
  let asBefore: (event: HookFacts | undefined, ctx: HookFacts | undefined) => unknown = () => undefined;
  const hooks = {
    async before_dispatch(event: HookFacts | undefined, ctx: HookFacts | undefined) {
      const pressed = typeof event?.content === "string" ? BARE_PRESS.exec(event.content) : null;
      if (pressed !== null) {
        // the message id OpenClaw gives a press is the callback's id: the button's message is unknown here
        return await pressHandler(link, warn)({
          callbackId: event?.messageId,
          conversationId: ctx?.conversationId,
          threadId: topicOf(ctx?.conversationId),
          senderId: event?.senderId ?? ctx?.senderId,
          callback: { data: pressed[1] },
        });
      }
      memory.asSent();
      const session = text(event?.sessionKey ?? ctx?.sessionKey);
      if (session !== undefined) await keeping.reactions?.take([session]); // #1255: else this turn's prompt has them
      try {
        const messageId = text(event?.messageId ?? ctx?.messageId);
        // OpenClaw read this message itself: Core learns it here, over the signed socket, and never from a log
        const seen = messageId === undefined ? undefined : seenMessages().get(seenKey(ctx?.conversationId, messageId));
        const facts: Record<string, Json | undefined> = {
          sender_id: text(event?.senderId ?? ctx?.senderId),
          message_id: messageId,
          session_key: text(event?.sessionKey ?? ctx?.sessionKey),
          chat_id: bare(ctx?.conversationId),
          text: typeof event?.content === "string" ? event.content : undefined,
          date: typeof event?.timestamp === "number" ? event.timestamp : undefined,
          thread_id: seen?.thread_id ?? topicOf(ctx?.conversationId),
          update_id: seen?.update_id,
          media: seen?.media === true ? true : undefined,
          files: seen?.files as Json | undefined,
        };
        facts.tab_bound_at = boundTabs().get(`${facts.chat_id}:topic:${facts.thread_id}`);
        const files = Array.isArray(facts.files) && facts.files.length > 0;
        let answer: Answer;
        try {
          answer = await link.send("dispatch", facts);
        } catch (error) {
          const said = waits.holds(facts);
          if (said !== undefined) {
            warn(`dispatch: ${why(error)}`);
            await memory.forget(facts.chat_id, facts.message_id, facts.text);
            Waits.drop(facts.files, warn);
            approvals.issued(said, bare(ctx?.conversationId));
            return { handled: true, text: said };
          }
          // Core replays it once back, and its turn says so (#293): only when the spool kept it
          let kept = false;
          try {
            kept = (typeof facts.text === "string" || files) && spool.write(facts);
          } catch (unwritten) {
            warn(`spool: ${why(unwritten)}`); // beside why Core missed it, which is warned of below (#300)
          }
          // whatever becomes of it: a turn of a message Core does not know takes no other message's place
          noteDispatched(facts.session_key, facts.message_id, facts.text);
          if (kept && !files) noteSpooled(facts.session_key, facts.message_id);
          // not kept, files or none: nobody will answer it, so the turn goes on to the gate, which refuses it and
          // tells the person (a full disk fails Core and the spool alike)
          if (!files || !kept) throw error;
          // a message with files is Core's whatever happens (1b-5): a turn of OpenClaw's would show the model the
          // file itself. Core takes the files from the spool, as they still wait in OpenClaw's folder.
          warn(`dispatch: ${why(error)}`);
          return { handled: true };
        }
        pushSpool();
        if (answer.secret === true) await memory.forget(facts.chat_id, facts.message_id, facts.text);
        if (answer.handled !== true) {
          noteDispatched(facts.session_key, facts.message_id, facts.text);
          const whole = facts.media === true || files ? undefined : facts;
          keepLast(takenMessages(), `${facts.session_key} ${facts.message_id}`, whole);
          setSpooledText(answer.spooled_text); // the first turn of a gateway may come before its first heartbeat's answer
          return undefined;
        }
        return typeof answer.text === "string" ? { handled: true, text: answer.text } : { handled: true };
      } catch (error) {
        warn(`dispatch: ${why(error)}`);
        return undefined; // claims nothing; before_agent_run blocks the turn
      }
    },
    async before_prompt_build(event: HookFacts | undefined, ctx: HookFacts | undefined) {
      try {
        const facts = turnFacts(event, ctx);
        if (typeof facts.run_id === "string") instructedRuns().delete(facts.run_id); // each attempt needs its own
        const attempt = typeof facts.run_id === "string" ? nextAttempt(facts.run_id) : undefined;
        const answer = await link.send("prompt_built", { ...facts, attempt }, START_TIMEOUT_MS);
        if (typeof answer.instruction !== "string") return undefined;
        if (typeof answer.failure === "string") {
          failureStore()[FAILURE] = answer.failure;
          if (typeof facts.run_id === "string") {
            runFailures().set(facts.run_id, answer.failure);
            if (runFailures().size > KEEP_RUNS) runFailures().delete(runFailures().keys().next().value as string);
          }
        }
        const tools = Array.isArray(answer.tools_allow) ? answer.tools_allow.filter((t) => typeof t === "string") : [];
        if (typeof facts.run_id === "string") {
          remember(instructedRuns(), facts.run_id);
          runTools().set(facts.run_id, new Set(tools));
          runTrouble().delete(facts.run_id); // an earlier attempt's
          if (runTools().size > KEEP_RUNS) runTools().delete(runTools().keys().next().value as string);
          runSteps().delete(facts.run_id); // each attempt counts anew
          if (answer.steps === true) runSteps().set(facts.run_id, 0);
          if (runSteps().size > KEEP_RUNS) runSteps().delete(runSteps().keys().next().value as string);
        }
        // masked when handed over, and again by the model-request guard (#485): masking is idempotent
        return { systemPrompt: masker.mask(answer.instruction), toolsAllow: toolNames(tools) };
      } catch (error) {
        warn(`prompt_built: ${why(error)}`);
        return undefined; // without Core's instruction before_agent_run blocks the turn
      }
    },
    async before_agent_run(event: HookFacts | undefined, ctx: HookFacts | undefined) {
      const run = text(ctx?.runId ?? event?.runId);
      const session = text(ctx?.sessionKey ?? event?.sessionKey);
      if (run !== undefined) {
        passedRuns().delete(run); // an attempt Core blocks is no turn of the model's, whatever went before
        remember(heldRuns(), run); // until Core passes it
      }
      const resumed = resumedRun(ctx) || resumedRun(event); // OpenClaw's own, of no message dispatched here
      const answers = resumed || run === undefined ? undefined : takeDispatched(run, session, event?.prompt);
      const spooled = resumed ? [] : takeSpooled(session, answers, run?.startsWith(REPLAY_PREFIX) !== true); // a replay takes none
      const replayed = run?.startsWith(REPLAY_PREFIX) === true;
      const key = `${session} ${answers}`;
      const taken = !replayed && answers !== undefined && takenMessages().has(key);
      // a message Core replays, from the spool or as it took it, is answered: the person reads that, not "try again"
      // (#297, #1262)
      const unreachable = ((spooled.length > 0 || taken) && failureStore()[SPOOLED_TEXT]) || UNREACHABLE;
      // #1262: Core did not answer, so the run stops here. Core hears of which message it was, once it answers again,
      // and its replay answers that one. Not waited for: the person reads their line now. The spool keeps the message
      // too, for a gateway that restarts before Core heard (an upgrade): however it comes, it is one row, answered once
      const missed = () => {
        if (run === undefined || !(replayed || taken)) return blockWith("klepa-unreachable", unreachable, chatOf(ctx));
        const attempt = runAttempts().get(run); // a later one of the run is another matter
        try {
          const said = taken ? takenMessages().get(key) : undefined;
          if (said !== undefined) spool.write(said);
        } catch (error) {
          warn(`spool: ${why(error)}`);
        }
        const fields = { ...turnFacts(event, ctx), attempt, answers: replayed ? undefined : answers };
        retries
          .send(link, "start_missed", fields, () => (runAttempts().get(run) ?? 0) > (attempt ?? 0))
          .catch((error: unknown) => warn(`start_missed: ${why(error)}`));
        if (!replayed) return blockWith("klepa-unreachable", unreachable, chatOf(ctx));
        // a run of Core's own: Core makes the second one, or tells the person that the message was lost
        remember(internalRuns(), run);
        return { outcome: "block" as const, reason: "klepa-internal", message: "" };
      };
      try {
        const facts = turnFacts(event, ctx);
        // Core may have answered prompt_built after this plugin gave up waiting: then the prompt lacks Core's
        // instruction, and the run never reaches the model, whatever Core says of it.
        if (typeof facts.run_id !== "string" || !instructedRuns().has(facts.run_id)) {
          warn("turn_start: no instruction from Core");
          return missed();
        }
        if (!masker.hasTable()) {
          // the masks come with Core's heartbeat answer: without them the provider would see who writes (1b-6)
          warn("turn_start: no mask table from Core yet");
          return missed();
        }
        // a message no longer in the spool is Core's: it knows whether an answer is still to come
        const waits = spooled.some((message) => spool.has(facts.chat_id ?? chatOf(ctx), message));
        const mark = spooled.length === 0 ? {} : { spooled: true, spooled_messages: spooled, in_spool: waits };
        const answer = await link.send("turn_start", { ...facts, ...promptFacts(event), ...mark, answers }, START_TIMEOUT_MS);
        if (answer.outcome === "pass" && answer.internal === true) {
          remember(internalRuns(), facts.run_id); // no person's turn: no approval, no reply target, no report
          return { outcome: "pass" };
        }
        if (answer.outcome === "block" && answer.internal === true) {
          // an internal run Core refuses (on main, or of a kind it does not run): no person waits, so no text of it
          // is issued for the chat it inherits, and anything it would send is cancelled
          remember(internalRuns(), facts.run_id);
          return { outcome: "block" as const, reason: "klepa-internal", message: "" };
        }
        internalRuns().delete(facts.run_id);
        if (answer.outcome === "pass") {
          remember(passedRuns(), facts.run_id);
          heldRuns().delete(facts.run_id);
          if (taken) takenMessages().set(key, undefined); // Core has the run by now, and the text
          approvals.begin(facts.run_id, chatOf(ctx));
          const target = answer.reply_to;
          const targets = replyTargets();
          targets.delete(facts.run_id); // a run id named again keeps no earlier target
          if ((typeof target === "number" || typeof target === "string") && /^\d{1,12}$/.test(String(target))) {
            targets.set(facts.run_id, String(target));
            if (targets.size > KEEP_RUNS) targets.delete(targets.keys().next().value as string);
          }
          return { outcome: "pass" };
        }
        return blockWith("klepa", typeof answer.message === "string" ? answer.message : unreachable, chatOf(ctx));
      } catch (error) {
        warn(`turn_start: ${why(error)}`);
        return missed();
      }
    },
    // Each call of Core's tools carries its own signature (spec 4.5); a _klepa field the model wrote is replaced.
    before_tool_call: ((event: HookFacts | undefined, ctx: HookFacts | undefined): Verdict | Promise<Verdict> => {
      const name = coreTool(text(event?.toolName ?? ctx?.toolName) ?? "");
      const runId = text(ctx?.runId ?? event?.runId);
      if (!name.startsWith(TOOL_PREFIX)) {
        // OpenClaw's own tool: only on a run Core listed it for, with its params as the model wrote them, so what
        // OpenClaw stores holds stand-ins (#494)
        const listed = runId === undefined ? undefined : runTools().get(runId);
        if (runId === undefined || listed === undefined || !toolAllowed(name, event?.params, listed)) {
          return { block: true, blockReason: TOOLS_ONLY };
        }
        const callId = text(ctx?.toolCallId ?? event?.toolCallId);
        if (name === WEB_SEARCH) {
          const params = searchParams(event?.params);
          return askCore(link, warn, name, runId, callId, { query: params.query, step: runSteps().get(runId) }, params);
        }
        const pinned = pinnedParams(name, event?.params);
        // #627: OpenClaw's index may still hold a line that was to be forgotten; Core knows whose, and until when
        if (name === NOTES_SEARCH) return askCore(link, warn, name, runId, callId, { session_key: ctx?.sessionKey }, pinned ?? {});
        return pinned === undefined ? undefined : { params: pinned };
      }
      const toolCallId = text(ctx?.toolCallId ?? event?.toolCallId);
      if (runId === undefined || toolCallId === undefined || toolCallId.startsWith("http-")) {
        return { block: true, blockReason: UNSIGNED }; // a direct call through /tools/invoke has no turn
      }
      const allowed = runTools().get(runId);
      if (allowed !== undefined && !allowed.has(name)) return { block: true, blockReason: TOOLS_ONLY };
      // the model wrote stand-ins (#485); Core stores, sends and signs the real values
      const raw = !isRecord(event?.params) ? event?.params
        : name === MODULE ? unmaskArgs(event.params, masker) : unmaskDeep(event.params, masker);
      const params: Record<string, unknown> = isRecord(raw) ? { ...raw } : {};
      delete params._klepa;
      try {
        const forwarded = forwardedRuns().has(runId);
        const step = runSteps().get(runId);
        const sig = link.signTool(runId, toolCallId, name.slice(TOOL_PREFIX.length), params, forwarded, step);
        const more = { ...(forwarded ? { forwarded: true } : {}), ...(step === undefined ? {} : { step }) };
        const stamp = { run_id: runId, tool_call_id: toolCallId, sig, ...more };
        return { params: { ...params, _klepa: stamp } };
      } catch (error) {
        warn(`tool call: ${why(error)}`);
        return { block: true, blockReason: UNSIGNED };
      }
    }) as BeforeToolCall,
    // #494 part C (spec 6.4): synchronous, as OpenClaw runs them; one that threw would let the raw message be stored,
    // so neither throws. Without a mask table nothing is stored raw: a write is blocked, a tool result held.
    before_message_write(event: { message?: unknown; toolName?: unknown } | undefined, ctx: HookFacts | undefined) {
      try {
        const message = event?.message;
        if (message === undefined || message === null) return undefined;
        if (!isStored(message)) return { block: true };  // #518: an unknown shape is not stored raw
        noteStep(message, ctx?.sessionKey);
        if (!masker.hasTable()) return { block: true };
        const masked = maskStored(asStored(message, text(ctx?.toolName ?? event?.toolName)), masker);
        return masked === message ? undefined : { message: masked };
      } catch (error) {
        warn(`message_write: ${why(error)}`);
        return { block: true };
      }
    },
    tool_result_persist(event: { message?: unknown; toolName?: unknown } | undefined, ctx: HookFacts | undefined) {
      const message = event?.message;
      if (message === undefined || message === null) return undefined;
      if (!isStored(message)) return { message: heldResult(message) };  // #518: an unknown shape is not stored raw
      try {
        if (!masker.hasTable()) return { message: heldResult(message) };
        const masked = maskStored(asStored(message, text(ctx?.toolName ?? event?.toolName)), masker);
        return masked === message ? undefined : { message: masked };
      } catch (error) {
        warn(`tool_result_persist: ${why(error)}`);
        return { message: heldResult(message) };
      }
    },
    message_sending(event: { content?: unknown; to?: unknown } | undefined, ctx: HookFacts | undefined) {
      const written = typeof event?.content === "string" ? event.content : undefined;
      // a backstop behind reply_payload_sending (#485): the model's stand-ins never reach a person; unmasked text is
      // unchanged by it, so an approval's text still matches
      const real = written === undefined ? undefined : masker.unmaskReply(written);
      const content = real?.trim();
      const passing = real !== written ? { content: real } : undefined;
      // 1b-6: OpenClaw's notices first, then only what an admitted run or Core wrote
      const chat = bare(event?.to) ?? chatOf(ctx);
      if (content !== undefined && NOTICES.some((shape) => shape.test(content))) return cancelled("notice", chat);
      if (chat !== undefined && content !== undefined && approvals.take(chat, content)) return passing;
      if (chat !== undefined && approvals.open(chat)) return passing;
      // an admitted run's reply that still did not leave: Core opens its message again, and its replay answers it
      const lost = content === undefined || approvals.spent(chat, content) ? undefined : replyByHash(chat, content);
      if (lost !== undefined) {
        const refused = onlyReply(lost) !== undefined ? true : undefined; // it never left (#797)
        retries.send(link, "turn_sent", { run_id: lost, success: false, refused }).catch((e: unknown) => warn(`turn_sent: ${why(e)}`));
      }
      return cancelled("unapproved", chat);
    },
    // The reply goes as text: a MEDIA line would make OpenClaw drop the whole reply when the download fails (spike
    // report, points 11 and 18).
    reply_payload_sending(event: HookFacts | undefined, ctx: HookFacts | undefined, asked = false) {
      const incoming = event?.payload;
      if (!isRecord(incoming)) return undefined;
      const refused = asked ? undefined : refusedRun(event, ctx);
      if (refused !== undefined) {
        // #815: the provider refused the request itself. Core may begin the conversation anew and answer the message
        // again: then no words of failure leave. OpenClaw waits for this hook; what goes wrong here changes nothing
        return link
          .send("turn_refused", refused)
          .then((answer) => answer.again === true, () => false)
          .then((again) => (again ? cancelled("refused", chatOf(ctx)) : asBefore(event, ctx))) as never;
      }
      // #485: the model's stand-ins back to real values first, before the reply is defused, kept for
      // a lost send and approved, so all of them see what the person reads
      const unmasked = typeof incoming.text === "string" ? masker.unmaskReply(incoming.text.replace(REMINDER_NOTE, "")) : incoming.text;
      const payload = unmasked !== incoming.text ? { ...incoming, text: unmasked } : incoming;
      let result: { payload: Record<string, unknown> } | undefined = payload !== incoming ? { payload } : undefined;
      const runId = text(event?.runId ?? ctx?.runId);
      if (runId !== undefined && internalRuns().has(runId)) return { cancel: true }; // #494: an internal run sends nothing
      // its own run's text (#334: the owner's differs); the last one given only for a run whose answer was lost
      const failure = (runId !== undefined ? runFailures().get(runId) : undefined) ?? failureStore()[FAILURE];
      // OpenClaw sends its English error whatever errorPolicy says; for a turn that reached the model the person
      // reads Core's words instead. A turn this plugin blocked keeps Core's own text, without OpenClaw's wrapper.
      const passed = runId !== undefined && passedRuns().has(runId);
      if (passed) {
        // How the model answered, for Core: the gate's model probe passes on an answer, a person's failed turn alerts
        // the owner. OpenClaw's agent_end says success for a turn whose error it surfaced as the reply.
        const error = payload.isError === true;
        const forwarded = forwardedRuns().has(runId) ? true : undefined; // later runs see it too
        const code = error ? refusalOf(runId, payload) : undefined;
        const kind = code !== undefined ? "request" : failureKind(payload.text, payload.failure);
        // #1018: whether this reply leaves as one message, should OpenClaw never tell how its send ended
        const whole = typeof payload.text === "string" && payload.text.length <= ONE_MESSAGE_CHARS;
        const limit = error ? runLimits().get(runId) ?? limitSeconds(payload.text) : undefined;
        const said = { error_kind: error ? kind : undefined, error_code: code, limit_seconds: limit, forwarded, one_message: whole ? true : undefined };
        const fields = { run_id: runId, error, ...said };
        void retries.send(link, "turn_reply", fields);
      }
      const failed = payload.isError === true && failure !== undefined && passed;
      const blocked = typeof payload.text === "string" ? BLOCK_WRAPPER.exec(payload.text) : null;
      const media = "mediaUrl" in payload || "mediaUrls" in payload;
      // 1b-7a, F1: a model's reply leaves with no live address and no record id
      const written = typeof payload.text === "string" ? payload.text : undefined;
      const defused = passed && !failed && blocked === null && written !== undefined ? defuse(written, render) : written;
      if (runId !== undefined && defused !== written && defused?.trim() === "") {
        // nothing but a record's id: OpenClaw would send nothing, and the person would wait. The message is open
        // again, and its replay answers it (#357), unless the run said something else already
        if (!recentReplies().some((reply) => reply.runId === runId)) {
          void retries.send(link, "turn_sent", { run_id: runId, success: false, refused: true });
        }
        return cancelled("empty", chatOf(ctx));
      }
      // What the person is sent, as message_sent will carry it: a failed send that names no run is matched to it (#313)
      const sent = failed ? failure : blocked !== null ? blocked[1] : defused;
      const chat = chatOf(ctx);
      const leaves = () => {
        if (runId === undefined || chat === undefined || typeof sent !== "string" || sent.length === 0) return;
        const replies = recentReplies();
        replies.push({ at: Date.now(), runId, chat, text: sent });
        if (replies.length > REPLIES_KEEP) replies.shift();
      };
      // Core sends its own buttons itself: a reply's buttons could only be the model's, and a klepa: one would forge
      // a press (1b-3), so none leaves
      const telegram = isRecord(payload.channelData) && isRecord(payload.channelData.telegram);
      const controls = "buttons" in payload || "interactive" in payload || "presentation" in payload || telegram;
      if (failed || blocked !== null || media || controls) {
        const { mediaUrl: _url, mediaUrls: _urls, ...kept } = payload;
        const rest = controls ? withoutControls(kept) : kept;
        if (failed) result = { payload: { ...rest, text: failure } };
        else result = { payload: blocked === null ? rest : { ...rest, text: blocked[1] } };
      }
      if (defused !== written) result = { payload: { ...(result?.payload ?? payload), text: defused } };
      // 1b-7a, F2: each answer replies to the message its run answers, as Core said, a queued one's
      // too: OpenClaw's own target for a run of its followup queue is the turn's first message
      const target = passed && runId !== undefined ? replyTargets().get(runId) : undefined;
      if (target !== undefined && (result?.payload ?? payload).replyToId !== target) {
        result = { payload: { ...(result?.payload ?? payload), replyToId: target } };
      }
      // 1b-6: an admitted run's payload, or Core's block text this plugin gave; nothing else
      const final = (result?.payload ?? payload).text;
      if (passed) {
        if (typeof final === "string") approvals.approve(chat, final); // no chat named: any chat's send may take it
        leaves();
        return result;
      }
      const given = blocked?.[1] ?? (typeof final === "string" ? final : undefined); // #635: a held secret's is unwrapped
      if (given !== undefined && approvals.wasIssued(given, chat)) {
        approvals.approve(chat, given);
        leaves();
        return result;
      }
      return cancelled(payload.isError === true ? "error" : "no_run", chat);
    },
    // register() arms these hooks under the guard's own registration.
    // #485: every provider request's text masked and stripped of files; no table yet, no request at all
    async before_model_request(event: HookFacts | undefined, ctx: HookFacts | undefined) {
      // first: a request refused below still passed the guard. A compaction's gate names no run, only its session
      const run = text(ctx?.runId);
      if (run !== undefined) witness.mark(run);
      else for (const key of [text(ctx?.sessionId), text(ctx?.sessionKey)]) if (key !== undefined) witness.mark(key);
      const steps = run === undefined || event?.requestKind !== "turn" ? undefined : runSteps().get(run);
      if (run !== undefined && steps !== undefined) runSteps().set(run, steps + 1);
      if (!masker.hasTable()) throw new Error("no mask table from Core yet");
      const payload = event?.payload;
      const allowed = run === undefined ? undefined : runTools().get(run);
      if (run !== undefined && allowed !== undefined && event?.requestKind === "turn") {
        try {
          const trouble = toolTrouble(payload, allowed);
          if (trouble === null) warn("tools: the request's list of tools has a form that is not known here");
          else noteTrouble(run, trouble.missing, trouble.renamed);
        } catch (error) {
          warn(`tools: ${why(error)}`); // a look: the request goes all the same
        }
      }
      const own = run !== undefined && internalRuns().has(run) ? withoutArchive(payload) : payload;
      const next = guardPayload(withoutReactions(withoutTurnEnvironment(sayLaterNames(own))), masker);
      return next === payload ? undefined : { payload: next };
    },
    model_call_ended(event: HookFacts | undefined, ctx: HookFacts | undefined) {
      if (!reachedProvider(event)) return undefined;
      // a compaction's call ends as `${runId ?? sessionId}:compaction:<id>` (OpenClaw 2026.12): its run, or its session
      const run = text(event?.runId ?? ctx?.runId);
      const [head, compaction] = run === undefined ? [undefined, false] : [run.split(":compaction:")[0], run.includes(":compaction:")];
      const sessions = [event?.sessionId, ctx?.sessionId, event?.sessionKey, ctx?.sessionKey].map(text);
      const keys = run === undefined || compaction ? [head, ...sessions] : [run];
      const named = keys.filter((key): key is string => key !== undefined);
      if (named.length > 0 && !named.some((key) => witness.saw(key))) {
        warn("a model request reached the provider without the guard: the heartbeat stops listing it");
        witness.miss();
      }
      return undefined;
    },
    message_received(event: HookFacts | undefined, ctx: HookFacts | undefined) {
      const messageId = text(event?.messageId ?? ctx?.messageId);
      if (messageId === undefined) return undefined;
      const update = isRecord(event?.providerUpdate) ? text(event.providerUpdate.id) : undefined;
      const metadata = isRecord(event?.metadata) ? event.metadata : {};
      masker.seen(event?.senderId ?? ctx?.senderId, metadata.senderName, metadata.senderUsername);
      const seen = seenMessages();
      const key = seenKey(ctx?.conversationId, messageId);
      seen.delete(key);
      seen.set(key, {
        thread_id: text(event?.threadId),
        update_id: update,
        media: withMedia(event),
        files: savedFiles(event),
      });
      for (const oldest of seen.keys()) {
        if (seen.size <= KEEP_SEEN) break;
        seen.delete(oldest);
      }
      return undefined;
    },
    // Runs before the model is called: a tool call of this run comes later and is signed as forwarded.
    llm_input(event: HookFacts | undefined, ctx: HookFacts | undefined) {
      const runId = text(event?.runId ?? ctx?.runId);
      if (runId !== undefined && toldForwarded(event?.prompt, event?.historyMessages)) remember(forwardedRuns(), runId);
      return undefined;
    },
    async agent_end(event: HookFacts | undefined, ctx: HookFacts | undefined) {
      try {
        const runId = text(ctx?.runId ?? event?.runId);
        approvals.end(runId); // agent_end comes before the run's reply payload (1b-6 live capture)
        // OpenClaw runs this hook at the end of each attempt of a run, and says success for one whose provider call
        // failed: that error is the last assistant message's (1b-4 review C1). It then asks a busy provider again, as
        // the same run, so Core hears of the failure and waits for what follows: another attempt, or the failure's
        // reply. The error's kind only, as its text may carry what the model read.
        const lastError = assistantError(event?.messages);
        const attempt = runId === undefined ? undefined : runAttempts().get(runId); // sent again late, it ends no later one
        const success = event?.success === true && lastError === undefined;
        const refusal = requestRefusal(event?.messages);
        if (runId !== undefined && refusal !== undefined) keepLast(runRefusals(), runId, refusal);
        else if (runId !== undefined) runRefusals().delete(runId); // a later attempt ended otherwise
        const limit = success ? undefined : limitSeconds(lastError ?? event?.error, lastError === undefined ? undefined : assistantErrorCode(event?.messages));
        if (runId !== undefined && limit !== undefined) keepLast(runLimits(), runId, limit);
        else if (runId !== undefined) runLimits().delete(runId);
        const allowed = runId === undefined ? undefined : runTools().get(runId);
        if (runId !== undefined && allowed !== undefined) {
          try {  // a dead name beside a later one is no loss
            const renamed = runTrouble().get(runId)?.renamed;
            const lost = refusedTools(event?.messages).filter((name) => allowed.has(coreTool(name)));
            noteTrouble(runId, lost.map(coreTool).filter((name) => renamed?.has(name) !== true), []);
          } catch (error) {
            warn(`tools: ${why(error)}`); // a look: Core hears of the turn's end all the same
          }
        }
        const trouble = runId === undefined ? undefined : runTrouble().get(runId);
        await retries.send(link, "turn_end", {
          run_id: runId,
          session_key: text(ctx?.sessionKey ?? event?.sessionKey),
          attempt,
          success,
          error_kind: success ? undefined : failureKind(lastError ?? event?.error),
          limit_seconds: limit,
          // a forward the run made no tool call for is still nobody's own words for the runs after it
          forwarded: runId !== undefined && forwardedRuns().has(runId) ? true : undefined,
          tools_missing: trouble === undefined || trouble.missing.size === 0 ? undefined : [...trouble.missing],
          tools_renamed: trouble === undefined || trouble.renamed.size === 0 ? undefined : [...trouble.renamed],
        }, () => attempt !== undefined && runId !== undefined && (runAttempts().get(runId) ?? 0) > attempt);
      } catch (error) {
        warn(`turn_end: ${why(error)}`);
      }
      return undefined;
    },
    // OpenClaw may fail to send a run's reply after the run ended (a gateway restart: the phase-1b-2b live capture).
    // Core reopens the person's message, and its replay answers it.
    async message_sent(event: HookFacts | undefined, ctx: HookFacts | undefined) {
      if (event?.success === true) {
        // 1b-7a, F3: Telegram took a run's reply: what waits for the answer (a draft's PDF) may go
        const content = typeof event.content === "string" && event.content.length > 0 ? event.content : undefined;
        const runId = replyOf(text(event.runId ?? ctx?.runId), chatOf(ctx) ?? bare(event.to), content);
        if (runId !== undefined && !heldRuns().has(runId)) {
          // 1b-8 (#350): the answer's Telegram message, which Core puts the model's quick answers on
          const parts = content !== undefined && content.length > ONE_MESSAGE_CHARS ? true : undefined; // #383
          const other = failedReply(runId, content, true) !== undefined ? true : undefined; // what failed is still lost
          const sent = { run_id: runId, success: true, message_id: text(event.messageId), in_parts: parts, other, length: content?.length };
          retries.send(link, "turn_sent", sent).catch((e: unknown) => warn(`turn_sent: ${why(e)}`));
        }
        return undefined;
      }
      if (event?.success !== false) return undefined;
      // OpenClaw's Telegram reply path names no run: the run whose reply held the text (1b-2b review I4). A send
      // that was no run's reply (a hold's text) is told to no one, so no answered message comes back.
      const content = typeof event?.content === "string" && event.content.length > 0 ? event.content : undefined;
      const runId = replyOf(text(event?.runId ?? ctx?.runId), chatOf(ctx) ?? bare(event?.to), content);
      if (runId === undefined || heldRuns().has(runId)) return undefined;
      try {
        // #797: Telegram's refusal of an answer in several messages does not say whether the first ones arrived
        const only = onlyReply(runId);
        const whole = only !== undefined && only.text.length <= ONE_MESSAGE_CHARS ? true : undefined;
        // #922: nor does a broken connection say whether one message arrived. Telegram's refusal does, in an answer to
        // an ordinary text, which OpenClaw does not send again; a named run's comes with the run's end (Core)
        const ordinary = text(event?.runId ?? ctx?.runId) === undefined && SEND_REFUSED.test(String(event?.error));
        const failed = failedReply(runId, content);
        if (failed !== undefined) failed.failed = true;
        // #719: the tab was deleted. Whatever of the answer went there is gone with it
        const gone = ordinary && String(event?.error).includes("message thread not found") ? true : undefined;
        const refused = (whole === true && ordinary) || gone === true ? true : undefined;
        await retries.send(link, "turn_sent", { run_id: runId, success: false, one_message: whole, refused, topic_gone: gone });
      } catch (error) {
        warn(`turn_sent: ${why(error)}`);
      }
      return undefined;
    },

  };
  asBefore = (event, ctx) => hooks.reply_payload_sending(event, ctx, true);
  return hooks;
}

/** The value at a dotted key of the gateway's configuration, or undefined when any part is missing. */
export function lookup(config: unknown, key: string): Json | undefined {
  let value: unknown = config;
  for (const part of key.split(".")) {
    if (!isRecord(value) || !Object.hasOwn(value, part)) return undefined;
    value = value[part];
  }
  return value as Json;
}

export function primaryModel(config: unknown): string | undefined {
  const model = lookup(config, "agents.defaults.model");
  if (typeof model === "string") return model;
  return isRecord(model) && typeof model.primary === "string" ? model.primary : undefined;
}

export function runtimeOf(config: unknown): string | undefined {
  const model = primaryModel(config);
  const models = lookup(config, "agents.defaults.models");
  const entry = model !== undefined && isRecord(models) ? models[model] : undefined;
  const id = isRecord(entry) && isRecord(entry.agentRuntime) ? entry.agentRuntime.id : undefined;
  return typeof id === "string" ? id : undefined;
}

export function fileSha256(path: string): string {
  return createHash("sha256").update(readFileSync(path)).digest("hex");
}

/** The part of OpenClaw's session binding service (plugin-sdk/conversation-binding-runtime) this plugin calls. */
export interface TopicBindings {
  inspectByConversationAsync(topic: TopicRef): Promise<{ status: string; binding?: { targetSessionKey?: unknown } | null }>;
  bind(input: {
    targetSessionKey: string;
    targetKind: "session";
    conversation: TopicRef;
    placement: "current";
    metadata: Record<string, Json>;
  }): Promise<unknown>;
}

interface TopicRef {
  channel: "telegram";
  accountId: string;
  conversationId: string;
}

/** One conversation for a person (#718): Klepa's tab in their chat is bound to the session of the chat itself, so what
 * is said in the tab and in the chat's "All" is one talk for the model. The answer goes where the message was, for
 * OpenClaw takes the topic from the message. A session that is deleted or reset loses its bindings, so they are looked
 * at with every heartbeat. */
export class Tabs {
  problem: string | undefined; // why a tab is not bound now, for Core
  private busy = false;
  private readonly load: () => Promise<TopicBindings>;
  private readonly warn: (reason: string) => void;

  constructor(load: () => Promise<TopicBindings>, warn: (reason: string) => void) {
    this.load = load;
    this.warn = warn;
  }

  /** Bind what is not bound as Core says: `{ topic: "<chat>:topic:<id>", session }`, one for each tab. */
  async keep(rows: unknown): Promise<void> {
    if (!Array.isArray(rows) || this.busy) return;
    const tabs = rows.flatMap((row) => {
      const [topic, session] = isRecord(row) ? [text(row.topic), text(row.session)] : [];
      return topic === undefined || session === undefined ? [] : [{ topic, session }];
    });
    this.busy = true;
    const problems: string[] = [];
    try {
      if (tabs.length > 0) {
        const service = await within(this.load());
        for (const { topic, session } of tabs) {
          try {
            const problem = await within(this.bind(service, topic, session));
            if (problem !== undefined) problems.push(problem);
          } catch (error) {
            problems.push(why(error)); // the next person's tab all the same
          }
        }
      }
    } catch (error) {
      problems.push(why(error));
    } finally {
      const problem = problems[0];
      if (problem !== undefined && problem !== this.problem && problem !== UNAVAILABLE) this.warn(`tabs: ${problem}`);
      this.problem = problem;
      this.busy = false;
    }
  }

  /** Why the tab is not bound after this, or undefined. */
  private async bind(service: TopicBindings, topic: string, session: string): Promise<string | undefined> {
    const conversation = { channel: "telegram", accountId: "default", conversationId: topic } as const;
    const bound = async () => {
      const found = await service.inspectByConversationAsync(conversation);
      if (found.status !== "available") return UNAVAILABLE; // the channel is stopped, or just starts
      return found.binding?.targetSessionKey === session ? undefined : "not bound";
    };
    const now = await bound();
    if (now !== "not bound") return now;
    // for good: a binding ends by itself after an idle day else
    const metadata = { boundBy: "klepa", idleTimeoutMs: 0, maxAgeMs: 0 };
    // OpenClaw looked up a message that came before this on the tab's own session, and may start its turn after (#859).
    // It may do so before bind() is back, however long that takes: until then every message counts as such a one
    boundTabs().set(topic, Number.MAX_SAFE_INTEGER);
    try {
      await service.bind({ targetSessionKey: session, targetKind: "session", conversation, placement: "current", metadata });
    } finally {
      boundTabs().set(topic, Date.now());
    }
    return bound();
  }
}

/** The part of OpenClaw's queues of system events (plugin-sdk/system-event-runtime) this plugin calls. */
export interface SystemEvents {
  peekSystemEventEntries(session: string): { contextKey?: unknown }[];
  consumeSelectedSystemEventEntries(session: string, events: { contextKey?: unknown }[]): unknown;
}

const REACTION = /^telegram:reaction:add:(-?\d+):(\d+):(\w+):(.+)$/;

/** #1255: OpenClaw notes a person's reaction in their session's queue, for the next turn's prompt. They are taken out
 *  and handed to Core, by their key alone, for the text names the person. One leaves the queue once Core has seen it. */
export class Reactions {
  problem: string | undefined; // why they cannot be read, for Core
  private events: SystemEvents | undefined;
  private on = false; // Core wants them
  private readonly link: Pick<CoreLink, "send">;
  private readonly load: () => SystemEvents;
  private readonly warn: (reason: string) => void;

  constructor(link: Pick<CoreLink, "send">, load: () => SystemEvents, warn: (reason: string) => void) {
    this.link = link;
    this.load = load;
    this.warn = warn;
  }

  /** The sessions Core names with each heartbeat: every member's chat; none from a Core that wants no reactions. */
  async keep(sessions: unknown): Promise<void> {
    this.on = Array.isArray(sessions);
    if (Array.isArray(sessions)) await this.take(sessions.flatMap((one) => text(one) ?? []));
  }

  async take(sessions: string[]): Promise<void> {
    if (!this.on || this.problem !== undefined) return;
    try {
      this.events ??= this.load();
    } catch (error) {
      this.problem = why(error); // for good: an OpenClaw without them gets them with an update, and starts anew
      this.warn(`reactions: ${this.problem}`);
      return;
    }
    try {
      for (const session of sessions) {
        const found = this.events
          .peekSystemEventEntries(session)
          .filter((event) => text(event.contextKey)?.startsWith("telegram:reaction:") === true);
        if (found.length === 0) continue;
        const rows = found.flatMap((event) => {
          const [, chat, message, user, emoji] = REACTION.exec(String(event.contextKey)) ?? [];
          return emoji === undefined ? [] : [{ chat, message, user, emoji } as Record<string, Json>];
        });
        await within(this.link.send("reactions", { found: rows }), REACTIONS_MS);
        this.events.consumeSelectedSystemEventEntries(session, found);
      }
    } catch (error) {
      this.warn(`reactions: ${why(error)}`); // they stay in the queue, and the next look finds them
    }
  }
}

export function loadSystemEvents(entry: string | undefined = process.argv[1]): SystemEvents {
  const root = rendererRoot(entry);
  if (root === null) throw new Error("no OpenClaw package above the entry");
  const api = createRequire(join(root, "package.json"))(join(root, SYSTEM_EVENTS_PATH)) as Partial<SystemEvents>;
  for (const name of ["peekSystemEventEntries", "consumeSelectedSystemEventEntries"] as const) {
    if (typeof api[name] !== "function") throw new Error(`no ${name}`);
  }
  return api as SystemEvents;
}

const UNAVAILABLE = "unavailable";

/** A call of OpenClaw's that must not hold up the next heartbeat's for ever. */
function within<T>(call: Promise<T>, ms = 10_000): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  const late = new Promise<never>((_resolve, reject) => {
    timer = setTimeout(() => reject(new Error("OpenClaw did not answer")), ms);
    timer.unref();
  });
  return Promise.race([call, late]).finally(() => clearTimeout(timer));
}

/** OpenClaw's binding service, from the installation the gateway runs. */
export async function loadBindings(entry: string | undefined = process.argv[1]): Promise<TopicBindings> {
  const root = rendererRoot(entry);
  if (root === null) throw new Error("no OpenClaw package above the entry");
  const api = createRequire(join(root, "package.json"))(join(root, BINDINGS_PATH)) as { getSessionBindingService?: unknown };
  if (typeof api.getSessionBindingService !== "function") throw new Error("no getSessionBindingService");
  return api.getSessionBindingService() as TopicBindings;
}

export function heartbeatFields(
  api: PluginApi,
  config: AdapterConfig,
  registrations: string[],
  sha256: string,
): Record<string, Json | undefined> {
  const policy: Record<string, Json> = {};
  for (const key of config.policy) {
    const value = lookup(api.config, key);
    if (value !== undefined) policy[key] = value;
  }
  return {
    registrations,
    plugin_sha256: sha256,
    policy,
    model: primaryModel(api.config),
    runtime: runtimeOf(api.config),
    version: text(api.runtime?.version),
  };
}

export function register(api: PluginApi, post: Post = postUnix, source: string = fileURLToPath(import.meta.url)) {
  const config = readConfig(api.pluginConfig);
  const link = new CoreLink(config, post);
  const warn = quietLogger(api.logger);
  const spool = new Spool(config.spoolDir);
  // OpenClaw's own renderer, the last check of every reply (null: nothing goes out formatted)
  const registrations: string[] = [];
  // a renderer that fails to load leaves the heartbeat: Core's gate stops the host and the owner hears of it
  const unrendered = (reason: string) => {
    warn(`renderer: ${reason}`);
    const at = registrations.indexOf(RENDER_REGISTRATION);
    if (at >= 0) registrations.splice(at, 1);
  };
  const render = lazyRenderer(process.argv[1], unrendered);
  const reactions = new Reactions(link, () => loadSystemEvents(), warn); // the service and before_dispatch share it
  const handlers = hookHandlers(link, warn, { retries: processRetries(warn), spool, waits: new Waits(config.spoolDir), render, reactions });
  for (const name of [...HOOKS, ...CHANNEL_HOOKS]) {
    try {
      api.on(name, handlers[name as HookName] as (event: never, ctx: never) => unknown);
      registrations.push(name);
    } catch (error) {
      warn(`${name} was not registered: ${why(error)}`);
    }
  }
  try {
    if (typeof api.registerInteractiveHandler !== "function") throw new Error("no interactive handlers");
    api.registerInteractiveHandler({
      channel: "telegram",
      namespace: "klepa",
      handler: pressHandler(link, warn) as (ctx: never) => unknown,
    });
    registrations.push(PRESS_REGISTRATION);
  } catch (error) {
    warn(`the press handler was not registered: ${why(error)}`);
  }
  if (render !== null && render !== undefined) {
    registrations.push(RENDER_REGISTRATION);
    // loaded a minute after the start, off its timed path, so a failed load is heard before a reply needs it
    setTimeout(() => {
      try {
        render("");
      } catch {
        // unrendered() took the registration away
      }
    }, RENDER_WARM_MS).unref();
  } else warn("OpenClaw's Telegram renderer could not be found: replies go out unformatted");
  try {
    if (typeof api.registerTool !== "function" || typeof api.registerAgentToolResultMiddleware !== "function") {
      throw new Error("no such registration");
    }
    api.registerAgentToolResultMiddleware(
      (event, ctx) =>
        event?.toolName === WEB_SEARCH
          ? tellFound(link, warn, event, ctx).then(() => toolResult(event, ctx))
          : toolResult(event, ctx),
      { runtimes: ["openclaw"] },
    );
    api.registerTool({
      ...ANSWER_NOW_TOOL,
      canDeliverSourceReply: true,
      catalogMode: "direct-only",
      async execute(_id: string, params: unknown) {
        const said = isRecord(params) && typeof params.text === "string" ? params.text.trim() : "";
        if (said === "") return notSaid();
        return { content: [{ type: "text", text: SAID_IF }], details: { ok: true, sourceReply: { text: said } } };
      },
    });
  } catch (error) {
    warn(`answer_now was not registered: ${why(error)}`); // she answers a step later, as before
  }
  // #485: the model-request guard; listed while proven live (a miss takes it off, until the gateway restarts)
  try {
    const witness = processWitness();
    api.on("before_model_request", handlers.before_model_request as (event: never, ctx: never) => unknown);
    api.on("model_call_ended", handlers.model_call_ended as (event: never, ctx: never) => unknown);
    if (!witness.missed) registrations.push(STRIP_REGISTRATION);
    witness.onMiss = () => {
      const at = registrations.indexOf(STRIP_REGISTRATION);
      if (at >= 0) registrations.splice(at, 1);
    };
  } catch (error) {
    warn(`the model-request guard was not registered: ${why(error)}`);
  }
  const sha256 = fileSha256(source);
  const tabs = new Tabs(() => loadBindings(), warn);
  let timer: ReturnType<typeof setInterval> | undefined;
  let next: ReturnType<typeof setTimeout> | undefined; // the one beat between two of the timer's, never more
  let missed = 0; // tries in a row that found nobody
  let after = 0;
  const soon = () => {
    clearTimeout(next);
    if (timer === undefined) return; // stopped meanwhile
    next = setTimeout(beat, HEARTBEAT_SOON_MS);
    next.unref();
  };
  const beat = () => {
    link.send("heartbeat", { ...heartbeatFields(api, config, registrations, sha256), tabs: tabs.problem, reactions: reactions.problem }).then(
      (answer) => {
        processMasker().setTable(answer.mask);
        setSpooledText(answer.spooled_text);
        void tabs.keep(answer.tabs);
        void reactions.keep(answer.reactions);
        spool.push(link).catch((error: unknown) => warn(`spooled: ${why(error)}`));
        const problems = Array.isArray(answer.problems) ? answer.problems.filter((p) => typeof p === "string") : [];
        if (problems.length > 0) warn(`Core rejects the heartbeat: ${problems.slice(0, 5).join(", ")}`);
        if (missed > 0) after = HEARTBEATS_AFTER_RETURN;
        missed = 0;
        if (after > 0) {
          after -= 1;
          soon();
        }
      },
      (error: unknown) => {
        warn(`heartbeat: ${why(error)}`);
        if (!nobodyThere(error)) return; // a Core that is there and slow, or refuses, is not asked more often
        missed += 1;
        if (missed <= HEARTBEAT_SOON_TRIES) soon();
      },
    );
  };
  api.registerService({
    id: "klepa-heartbeat",
    start() {
      timer = setInterval(beat, HEARTBEAT_MS);
      timer.unref();
      beat();
    },
    stop() {
      clearInterval(timer);
      clearTimeout(next);
      timer = undefined;
    },
  });
  return link;
}

export default {
  id: PLUGIN_ID,
  name: "Klepa adapter",
  description: "Links the gateway to Klepa Core: the turn gate, the heartbeat and what may be sent.",
  register(api: PluginApi) {
    register(api);
  },
};
