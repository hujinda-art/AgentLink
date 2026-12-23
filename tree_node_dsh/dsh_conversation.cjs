'use strict';

/**
 * Read a DSH native session log and return a safe conversation label.
 *
 * Usage: node dsh_conversation.cjs <session-log-path> <exact-session-id>
 *
 * The path must already be resolved and validated by the Python adapter. The
 * log is a concatenation of independent zstd frames, each containing JSONL
 * events. Only the exact session id from the leading `type: "session"` event
 * is accepted. The helper prints exactly one JSON object:
 *
 *   {"title":"...","preview":"..."}   // either key may be omitted
 *   {}                                // no exact match / unreadable stream
 *
 * `title` comes from the latest `session/title` event. `preview` is the first
 * user message and can be used for display when no title exists.
 * Both are whitespace-collapsed, single-line, and at most 160 characters.
 * No other conversation content is ever printed.
 */

const fs = require('node:fs');
const zlib = require('node:zlib');

const MAX_INPUT_BYTES = 256 * 1024 * 1024;
const MAX_FRAME_OUTPUT = 32 * 1024 * 1024;
const MAX_TOTAL_OUTPUT = 128 * 1024 * 1024;
const MAX_FRAMES = 100000;
const MAX_LINE_CHARS = 32 * 1024 * 1024;
const MAX_CHARS = 160;

function clean(value) {
  let text = '';
  if (typeof value === 'string') {
    text = value;
  } else if (value && typeof value === 'object') {
    if (typeof value.text === 'string') text = value.text;
    else if (typeof value.value === 'string') text = value.value;
    else if (typeof value.content === 'string') text = value.content;
  }
  const collapsed = text.replace(/\s+/gu, ' ').trim();
  const chars = Array.from(collapsed);
  return chars.length > MAX_CHARS ? chars.slice(0, MAX_CHARS).join('') : collapsed;
}

function collectText(value, out) {
  if (typeof value === 'string') {
    out.push(value);
    return;
  }
  if (Array.isArray(value)) {
    for (const part of value) collectText(part, out);
    return;
  }
  if (!value || typeof value !== 'object') return;
  // Content parts: keep plain text only; ignore tool calls/results and media.
  if (value.type !== undefined && value.type !== 'text') return;
  if (typeof value.text === 'string') {
    out.push(value.text);
    return;
  }
  if (typeof value.value === 'string') {
    out.push(value.value);
    return;
  }
  if (value.content !== undefined) collectText(value.content, out);
}

function userMessageText(data) {
  if (!data || typeof data !== 'object') return '';
  if (data.role !== 'user') return '';
  const parts = [];
  collectText(data.content, parts);
  return clean(parts.join(' '));
}

function createState(sessionId) {
  return {
    sessionId,
    buffer: '',
    matched: false,
    rejected: false,
    corrupt: false,
    title: '',
    preview: '',
    seenUser: false,
  };
}

function handleEvent(event, state) {
  if (!state.matched) {
    if (event?.type === 'session' && event.id === state.sessionId) {
      state.matched = true;
    } else {
      // A foreign header proves this file is not the requested conversation.
      state.rejected = true;
    }
    return;
  }
  if (!event || typeof event !== 'object' || typeof event.type !== 'string') return;
  if (event.type === 'session') {
    state.corrupt = true;
    return;
  }

  if (event.type === 'session/title') {
    const title = clean(event.data && event.data.title);
    if (title) state.title = title;
    return;
  }
  if (event.type === 'user/message' && !state.seenUser) {
    const text = userMessageText(event.data);
    if (text) {
      state.preview = text;
      state.seenUser = true;
    }
  }
}

function parseLine(line, state) {
  const trimmed = line.replace(/\r$/u, '').trim();
  if (!trimmed) return true;
  let event;
  try {
    event = JSON.parse(trimmed);
  } catch {
    state.corrupt = true;
    return false;
  }
  handleEvent(event, state);
  return !state.rejected && !state.corrupt;
}

function feedText(chunk, state, final = false) {
  state.buffer += chunk;
  let newline = state.buffer.indexOf('\n');
  while (newline !== -1) {
    const line = state.buffer.slice(0, newline);
    state.buffer = state.buffer.slice(newline + 1);
    if (!parseLine(line, state)) return false;
    newline = state.buffer.indexOf('\n');
  }
  if (state.buffer.length > MAX_LINE_CHARS) {
    state.corrupt = true;
    return false;
  }
  if (final && state.buffer) {
    // A complete trailing line may lack its final newline; a partial line is
    // simply ignored so an already-confirmed prefix stays usable.
    const tail = state.buffer;
    state.buffer = '';
    parseLine(tail, state);
  }
  return !state.rejected;
}

function resultFrom(state) {
  if (!state.matched || state.rejected) return {};
  const preview = state.preview || '';
  const title = state.title;
  const result = {};
  if (title) result.title = title;
  if (preview) result.preview = preview;
  return result;
}

function readConversation(logPath, sessionId) {
  if (typeof logPath !== 'string' || typeof sessionId !== 'string' || !sessionId) return {};
  let stat;
  try {
    stat = fs.statSync(logPath);
  } catch {
    return {};
  }
  if (!stat.isFile() || stat.size <= 0 || stat.size > MAX_INPUT_BYTES) return {};

  let data;
  try {
    data = fs.readFileSync(logPath);
  } catch {
    return {};
  }

  const state = createState(sessionId);
  const decoder = new TextDecoder('utf-8');
  let offset = 0;
  let totalOutput = 0;
  let frames = 0;

  while (offset < data.length && frames < MAX_FRAMES) {
    const remaining = MAX_TOTAL_OUTPUT - totalOutput;
    if (remaining <= 0) break;
    let frame;
    try {
      frame = zlib.zstdDecompressSync(data.subarray(offset), {
        info: true,
        maxOutputLength: Math.min(MAX_FRAME_OUTPUT, remaining),
      });
    } catch {
      break; // Keep whatever the confirmed prefix already produced.
    }
    const used = Number(frame && frame.engine && frame.engine.bytesWritten);
    if (!Number.isFinite(used) || used <= 0) break;
    offset += used;
    frames += 1;

    const output = frame.buffer;
    totalOutput += output.length;
    if (totalOutput > MAX_TOTAL_OUTPUT) break;
    if (!feedText(decoder.decode(output, { stream: true }), state)) break;
  }

  if (!state.rejected && !state.corrupt) {
    feedText(decoder.decode(), state, true);
  }
  return resultFrom(state);
}

function main() {
  const logPath = process.argv[2];
  const sessionId = process.argv[3];
  let result = {};
  try {
    result = readConversation(logPath, sessionId);
  } catch {
    result = {}; // Never leak paths or content in an error message.
  }
  process.stdout.write(JSON.stringify(result) + '\n');
}

if (require.main === module) main();

module.exports = { readConversation, clean, MAX_CHARS };
