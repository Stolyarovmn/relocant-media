import { api, db } from "sdk";
import { sql } from "sdk/db";
import { verifyIntakeAccess } from "../lib/preflight.js";

export default async function preflight(input, context) {
  if (context?.initData || context?.operator !== "relocant-preflight") {
    throw new Error("CLI preflight required");
  }
  return verifyIntakeAccess(input, api, () => db.get(sql`SELECT 1 AS connected`));
}
