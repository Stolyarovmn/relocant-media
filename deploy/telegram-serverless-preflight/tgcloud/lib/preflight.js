const usernamePattern = /^[A-Za-z][A-Za-z0-9_]{4,31}$/;

export async function verifyIntakeAccess(input, api, readDatabase) {
  const { bot, channel } = input ?? {};
  if (typeof bot !== "string" || !usernamePattern.test(bot) ||
      typeof channel !== "string" || !channel.startsWith("@") ||
      !usernamePattern.test(channel.slice(1))) {
    throw new Error("Expected BotFather username and public channel handle");
  }

  const identity = await api.getMe();
  if (identity?.is_bot !== true || !Number.isSafeInteger(identity.id) || identity.id < 1 ||
      identity.username?.toLowerCase() !== bot.toLowerCase()) {
    throw new Error("CLI project belongs to a different bot");
  }

  const member = await api.getChatMember({ chat_id: channel, user_id: identity.id });
  if (member?.status !== "administrator" || member.can_manage_direct_messages !== true) {
    throw new Error("Bot cannot manage the channel's direct messages");
  }

  const row = await readDatabase();
  if (row?.connected !== 1) throw new Error("Serverless database read did not succeed");

  return {
    status: "ready",
    bot: identity.username,
    channel,
    channel_direct_messages: true,
    database_read: true,
  };
}
