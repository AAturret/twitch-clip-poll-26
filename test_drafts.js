const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

const source = readFileSync(__dirname + "/drafts.js", "utf8");
const round = {
  token: "secret", server_time: 100, expires_at: 170,
  clips: [{ id: "one" }, { id: "two" }],
  tiers: [{ code: "A", max_clips: 1 }, { code: "B", max_clips: 2 }],
};

function tab(storage = new Map()) {
  const elements = {};
  let now = 9000000;
  let tick;
  const drafts = vm.runInNewContext(source + "\ndrafts", {
    Date: { now: () => now },
    setInterval(callback) { tick = callback; },
    clearInterval() { tick = null; },
    document: {
      getElementById(id) {
        return elements[id] ??= {
          addEventListener() {},
          classList: { add() {}, remove() {}, toggle() {} },
        };
      },
    },
    sessionStorage: {
      getItem: key => storage.get(key),
      setItem: (key, value) => storage.set(key, value),
      removeItem: key => storage.delete(key),
    },
  });
  return { drafts, elements, advance(seconds) { now += seconds * 1000; tick?.(); } };
}

test("refresh restores only eligible assignments in the same round", () => {
  const storage = new Map();
  const first = tab(storage).drafts;
  first.begin(round);
  first.save({ A: ["unknown", "one", "two"], B: ["one", "two"], C: ["two"] });
  assert.doesNotMatch([...storage.values()][0], /secret/);
  const resumed = tab(storage).drafts;
  assert.ok(resumed.hasDraft());
  const restored = resumed.begin({ ...round, server_time: 110 });
  assert.deepEqual(JSON.parse(JSON.stringify(restored)), { A: ["one"], B: ["two"] });
  resumed.save(restored);
  assert.deepEqual(Object.keys(resumed.begin({ ...round, expires_at: 171 })), []);
  resumed.save(restored);
  resumed.clear();
  assert.equal(storage.size, 0);
});

test("timer uses server duration, warns once and discards expired votes", () => {
  const { drafts, elements, advance } = tab();
  drafts.begin(round);
  drafts.save({ A: ["one"] });
  assert.equal(elements["round-time"].textContent, "Czas: 01:10");
  assert.ok(elements["round-notice"].hidden);
  advance(10);
  assert.equal(elements["round-notice"].hidden, false);
  assert.equal(drafts.expired(), false);
  advance(60);
  assert.ok(drafts.expired());
  assert.ok(elements["btn-submit"].disabled);
  drafts.save({ A: ["one"] });
  assert.equal(drafts.hasDraft(), false);
});

test("storage restrictions do not block voting", () => {
  const { drafts } = tab(null);
  drafts.begin(round);
  drafts.save({ A: ["one"] });
  assert.equal(drafts.hasDraft(), false);
  assert.equal(drafts.expired(), false);
});

test("the poll page loads the draft helper before its voting script", () => {
  const page = readFileSync(__dirname + "/poll.html", "utf8");
  const scripts = [...page.matchAll(/<script([^>]*)>([\s\S]*?)<\/script>/g)];
  assert.match(scripts[0][1], /src="\/drafts\.js"/);
  assert.ok(scripts.length > 1);
  new vm.Script([source, ...scripts.map(match => match[2])].join("\n"));
});
