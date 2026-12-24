// Whether this Node can run script/setup. Shared core: the same file in every bridge package. script/setup runs it
// before anything else, and setup.mjs loads it before any other module, so this file is the one place the question is
// answered. On a Node that cannot run setup it prints the reason and exits with code 1; otherwise it does nothing.
//
// Setup needs a Node that strips TypeScript types, to load extensions/endpoint.ts (process.features.typescript, on by
// default from Node 22.18 and 23.6), and Node 22.19 or later, which Pi needs.
//
// This file is written to run on Node 6 and later, so that an old Node reaches the message: ES2015 syntax only, no
// import or require, and only process.versions, process.features, process.stderr and process.exit.
"use strict";

const MIN_NODE = [22, 19, 0];
const found = String(process.versions.node);
const parts = found.split(".").map(Number);
let newEnough = true;
for (let i = 0; i < MIN_NODE.length; i++) {
  if (parts[i] !== MIN_NODE[i]) {
    newEnough = parts[i] > MIN_NODE[i];
    break;
  }
}
const strips = Boolean(process.features.typescript);
if (!strips || !newEnough) {
  process.stderr.write(
    `stop: Node 22.19 or later that strips TypeScript types is needed; on Node 23 that is 23.6 or later (found ${found}${
      strips ? "" : ", which does not strip TypeScript types"
    }).\n`
  );
  process.exit(1);
}
