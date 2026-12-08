import { strict as assert } from "node:assert";
import { test } from "node:test";
import { verifyIntakeAccess } from "../tgcloud/lib/preflight.js";

const testInput = { bot: "test_relocant_bot", channel: "@test_relocant_channel" };
const identity = { id: 123, is_bot: true, username: testInput.bot };

test("reads the expected bot identity, direct-message rights and Serverless database", async () => {
  const calls = [];
  const result = await verifyIntakeAccess(testInput, {
    getMe: async () => identity,
    getChatMember: async (args) => {
      calls.push(args);
      return { status: "administrator", can_manage_direct_messages: true };
    },
  }, async () => ({ connected: 1 }));

  assert.deepEqual(calls, [{ chat_id: testInput.channel, user_id: identity.id }]);
  assert.deepEqual(result, {
    status: "ready", bot: testInput.bot, channel: testInput.channel,
    channel_direct_messages: true, database_read: true,
  });
});

test("rejects a different bot before querying the channel or its database", async () => {
  await assert.rejects(verifyIntakeAccess(testInput, {
    getMe: async () => ({ ...identity, username: "different_bot" }),
    getChatMember: async () => assert.fail("unexpected channel lookup"),
  }, async () => assert.fail("unexpected database read")), /different bot/);
});

test("does not treat ordinary administrator access as direct-message access", async () => {
  await assert.rejects(verifyIntakeAccess(testInput, {
    getMe: async () => identity,
    getChatMember: async () => ({ status: "administrator" }),
  }, async () => assert.fail("unexpected database read")), /cannot manage/);
});

test("reports absent database readback as a failure", async () => {
  await assert.rejects(verifyIntakeAccess(testInput, {
    getMe: async () => identity,
    getChatMember: async () => ({ status: "administrator", can_manage_direct_messages: true }),
  }, async () => undefined), /database read/);
});

test("validates the input before calling Telegram", async () => {
  await assert.rejects(verifyIntakeAccess({ ...testInput, channel: "missing_at" }, {
    getMe: async () => assert.fail("unexpected identity lookup"),
  }, async () => assert.fail("unexpected database read")), /public channel handle/);
});
