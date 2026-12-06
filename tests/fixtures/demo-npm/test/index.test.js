const test = require("node:test");
const assert = require("node:assert");
const { publicProfile } = require("../index.js");

test("publicProfile leaves out private keys", () => {
  assert.deepStrictEqual(publicProfile({ name: "Ada", city: "London", password: "x" }), {
    name: "Ada",
    city: "London",
  });
});
